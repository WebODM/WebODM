# syntax=docker/dockerfile:1
FROM ubuntu:24.04 AS common
LABEL maintainer="Piero Toffanin <pt@masseranolabs.com>"

# Build-time variables
ARG DEBIAN_FRONTEND=noninteractive
ARG NODE_MAJOR=20
ARG PYTHON_VERSION=3.14
ARG RELEASE_CODENAME=noble
ARG WORKDIR=/webodm

# Run-time variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=$WORKDIR
ENV PROJ_LIB=/usr/share/proj
ENV NPM_CONFIG_AUDIT=false NPM_CONFIG_FUND=false NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_LOGLEVEL=error

#### Common setup ####

# Create and change into working directory
WORKDIR $WORKDIR

# Allow multi-line runs, break on errors and output commands for debugging.
# The following does not work in Podman unless you build in Docker
# compatibility mode: <https://github.com/containers/podman/issues/8477>
# You can manually prepend every RUN script with `set -ex` too.
SHELL ["sh", "-exc"]

RUN <<EOT
    # Common system configuration, should change very infrequently
    # Set timezone to UTC
    echo "UTC" > /etc/timezone
EOT

FROM common AS build

# Install Python deps -- install & remove cleanup build-only deps in the process
COPY requirements.txt ./

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    <<EOT
    # Build-time dependencies
    apt-get -qq update
    apt-get install -y --no-install-recommends curl ca-certificates gnupg cmake g++
    curl -fsSL 'https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xf23c5a6cf475977595c89f51ba6932366a755776' | gpg --dearmor -o /etc/apt/trusted.gpg.d/deadsnakes.gpg
    echo "deb http://ppa.launchpadcontent.net/deadsnakes/ppa/ubuntu $RELEASE_CODENAME main" > /etc/apt/sources.list.d/deadsnakes.list
    # Node.js deb source
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/trusted.gpg.d/nodesource.gpg
    echo "deb https://deb.nodesource.com/node_$NODE_MAJOR.x nodistro main" > /etc/apt/sources.list.d/nodesource.list
    # Nginx deb source (official stable)
    curl -fsSL https://nginx.org/keys/nginx_signing.key | gpg --dearmor -o /etc/apt/trusted.gpg.d/nginx.gpg
    echo "deb https://nginx.org/packages/ubuntu $RELEASE_CODENAME nginx" > /etc/apt/sources.list.d/nginx.list
    printf "Package: *\nPin: origin nginx.org\nPin: release o=nginx\nPin-Priority: 900\n" > /etc/apt/preferences.d/99nginx
    # Update package list
    apt-get update
    # Install common deps, starting with NodeJS
    apt-get -qq install -y nodejs
    # Python, GDAL, nginx, letsencrypt, psql
    apt-get install -y --no-install-recommends \
        python$PYTHON_VERSION python$PYTHON_VERSION-venv python$PYTHON_VERSION-dev build-essential git libproj-dev proj-bin gdal-bin \
        libgdal-dev libgeotiff-dev libcurl4-openssl-dev libxml2-dev zlib1g-dev nginx certbot gettext-base cron postgresql-client gettext tzdata
    # Create virtualenv
    python$PYTHON_VERSION -m venv $WORKDIR/venv
    # Build PDAL
    mkdir -p /staging/pdal && cd /staging/pdal
    curl -fsSL -o pdal.tar.gz https://github.com/PDAL/PDAL/releases/download/2.6.2/PDAL-2.6.2-src.tar.gz
    echo "9d532d745339cd793fbcab49ca56f05eb66779b8bd3e9f5c188c0238fee87d21  pdal.tar.gz" | sha256sum -c
    tar -xzf pdal.tar.gz --strip-components=1
    mkdir build && cd build
    cmake .. -DCMAKE_BUILD_TYPE=Release -DWITH_TESTS=OFF -DWITH_COMPLETION=OFF -DCMAKE_INSTALL_PREFIX=/usr/local
    make -j$(nproc)
    make install
    rm -rf /staging/pdal
    # Build entwine
    cd /staging
    git clone -b webodm https://github.com/WebODM/entwine && cd entwine
    mkdir build && cd build
    cmake .. -DWITH_TESTS=OFF -DWITH_ZSTD=OFF -DCMAKE_INSTALL_PREFIX=/staging/entwine/build/install
    make -j6
    make install
    cd /webodm
EOT

# Modify PATH to prioritize venv, effectively activating venv
ENV PATH="$WORKDIR/venv/bin:$PATH"

RUN --mount=type=cache,target=/root/.cache/pip \
    <<EOT
    # Install Python dependencies
    # Install pip
    pip install -U pip==26.0.1 setuptools==80.9.0 wheel==0.46.3
    # Install Python requirements, including correct Python GDAL bindings.
    # rasterio and pyproj are compiled against the system GDAL/PROJ
    pip install -r requirements.txt --no-binary rasterio,pyproj
    pip install gdal[numpy]=="$(gdal-config --version).*" --no-build-isolation
    # Cleanup build
    find $WORKDIR/venv/lib -type f \( -name '*.pyx' -o -name '*.pxd' -o -name '*.pxi' -o -name '*.c' -o -name '*.cpp' \) -delete
    rm -rf /tmp/* /var/tmp/*
EOT

# Install project Node dependencies
COPY package.json ./
RUN --mount=type=cache,target=/root/.npm \
    <<EOT
    npm install
    # Install webpack, webpack CLI
    npm install -g webpack@5.89.0 webpack-cli@5.1.4
EOT

# Copy remaining files
COPY . ./

# Defining this here allows for caching of previous layers.
ARG TEST_BUILD

RUN <<EOT
    # Final build steps (in one roll to prevent too many layers).
    # Setup cron
    chmod 0644 ./nginx/crontab
    ln -s ./nginx/crontab /var/spool/cron/crontabs/root
    # NodeODX setup
    chmod +x ./nginx/letsencrypt-autogen.sh
    ./nodeodm/setup.sh
    ./nodeodm/cleanup.sh
    # WebXR controller and hand models
    curl -fsSL -o /tmp/webxr-input-profiles.zip https://github.com/WebODM/WebODM/releases/download/v4.0.1/webxr-input-profiles.zip
    echo "525d91417ea654431d7acf3292d82de521f160f8cc6cdc4af8cca17696983590  /tmp/webxr-input-profiles.zip" | sha256sum -c
    rm -rf app/static/app/js/vendor/webxr-input-profiles
    python -m zipfile -e /tmp/webxr-input-profiles.zip app/static/app/js/vendor/webxr-input-profiles
    rm /tmp/webxr-input-profiles.zip
    # Run webpack build, Django setup and final cleanup
    webpack --mode production
    # Django setup
    python manage.py collectstatic --noinput
    python manage.py rebuildplugins
    python manage.py translate build --safe
    # Install ffmpeg
    python /webodm/app/scripts/install_ffmpeg.py
    # Remove stale temp files
    rm -rf /tmp/* /var/tmp/*
    # Remove auto-generated secret key (happens on import of settings when none is defined)
    rm /webodm/webodm/secret_key.py
EOT

FROM common AS app

# Modify PATH to prioritize venv, effectively activating venv
ENV PATH="$WORKDIR/venv/bin:$PATH"

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/root/.npm \
    <<EOT
    # Run-time dependencies
    apt-get -qq update
    apt-get install -y --no-install-recommends curl ca-certificates gnupg
    curl -fsSL 'https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xf23c5a6cf475977595c89f51ba6932366a755776' | gpg --dearmor -o /etc/apt/trusted.gpg.d/deadsnakes.gpg
    echo "deb http://ppa.launchpadcontent.net/deadsnakes/ppa/ubuntu $RELEASE_CODENAME main" > /etc/apt/sources.list.d/deadsnakes.list
    # Node.js deb source
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/trusted.gpg.d/nodesource.gpg
    echo "deb https://deb.nodesource.com/node_$NODE_MAJOR.x nodistro main" > /etc/apt/sources.list.d/nodesource.list
    # Nginx deb source (official stable)
    curl -fsSL https://nginx.org/keys/nginx_signing.key | gpg --dearmor -o /etc/apt/trusted.gpg.d/nginx.gpg
    echo "deb https://nginx.org/packages/ubuntu $RELEASE_CODENAME nginx" > /etc/apt/sources.list.d/nginx.list
    printf "Package: *\nPin: origin nginx.org\nPin: release o=nginx\nPin-Priority: 900\n" > /etc/apt/preferences.d/99nginx
    # Update package list
    apt-get update
    # Install common deps, starting with NodeJS
    apt-get -qq install -y nodejs
    # Python, GDAL, nginx, letsencrypt, psql, git, exiftool
    apt-get install -y --no-install-recommends \
        python$PYTHON_VERSION gdal-bin \
        nginx certbot logrotate gettext-base cron postgresql-client gettext tzdata git exiftool
    # Install webpack, webpack CLI
    npm install -g webpack@5.89.0 webpack-cli@5.1.4
    # Install splat-tools
    curl -fsSL "https://github.com/uav4geo/Splat-Tools/releases/download/v1.0.3/splat-tools-1.0.3-$(uname -m)-linux.tar.gz" | tar -xz -C /usr/bin --strip-components=1 "splat-tools-1.0.3-$(uname -m)-linux/splat-tools" && /usr/bin/splat-tools --version
    # Install cnxt
    curl -fsSL "https://github.com/WebODM/CNXT/releases/download/v1.0.0/cnxt-1.0.0-$(uname -m)-linux.tar.gz" | tar -xz -C /usr/bin --strip-components=1 "cnxt-1.0.0-$(uname -m)-linux/cnxt" && /usr/bin/cnxt --help > /dev/null 2>&1
    # Cleanup of build requirements
    apt-get autoremove -y
    apt-get clean
    rm -rf /var/lib/apt/lists/*
    # Remove stale temp files
    rm -rf /tmp/* /var/tmp/*
EOT

COPY --from=build /usr/local/bin/pdal /usr/bin/pdal
COPY --from=build /usr/local/lib/libpdal* /usr/lib/
COPY --from=build /staging/entwine/build/install/bin/entwine /usr/bin/entwine
COPY --from=build /staging/entwine/build/install/lib/libentwine* /usr/lib/
COPY --from=build /usr/bin/ffmpeg /usr/bin/ffmpeg
COPY --from=build $WORKDIR ./

VOLUME /webodm/app/media
