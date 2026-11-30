import React from 'react';
import PropTypes from 'prop-types';
import '../../css/modelview/Profile.scss';
import { _ } from '../../classes/gettext';

class ProfilePanel extends React.Component{
  static propTypes = {
    viewer: PropTypes.object.isRequired
  }

  constructor(props){
    super(props);

    this.state = {
      exportOpen: false
    };
  }

  componentDidMount(){
    const { viewer } = this.props;

    document.addEventListener("click", this.closeMenu);

    viewer.profileWindow = new Potree.ProfileWindow(viewer);
    viewer.profileWindowController = new Potree.ProfileWindowController(viewer);
  }

  componentWillUnmount(){
    document.removeEventListener("click", this.closeMenu);
  }

  closeMenu = (e) => {
    if (e.target.closest && e.target.closest(".mv-menu-toggle")) return;
    if (this.state.exportOpen) this.setState({exportOpen: false});
  }

  handlePointerDown = (e, w, h) => {
    if (e.button !== 0 || e.target.closest("button")) return;
    e.preventDefault();

    const root = this.root, parent = root.parentNode;
    const x = e.clientX, y = e.clientY;
    const left = root.offsetLeft, top = root.offsetTop, width = root.offsetWidth, height = root.offsetHeight;

    const move = e => {
      const dx = e.clientX - x, dy = e.clientY - y;
      if (!w && !h){
        root.style.left = Math.max(0, Math.min(parent.clientWidth - width, left + dx)) + "px";
        root.style.top = Math.max(0, Math.min(parent.clientHeight - height, top + dy)) + "px";
      }
      if (w) root.style.width = Math.max(320, Math.min(parent.clientWidth - left, width + dx)) + "px";
      if (h) root.style.height = Math.max(220, Math.min(parent.clientHeight - top, height + dy)) + "px";
      if (w || h) this.props.viewer.profileWindow.render();
    };
    const up = () => {
      document.removeEventListener("pointermove", move);
      document.removeEventListener("pointerup", up);
    };
    document.addEventListener("pointermove", move);
    document.addEventListener("pointerup", up);
  }

  render(){
    const { exportOpen } = this.state;

    return (<div id="profile_window" className="mv-profile"
                 style={{display: "none"}} ref={domNode => { this.root = domNode; }}>
      <div id="profile_titlebar" className="mv-profile-header" onPointerDown={e => this.handlePointerDown(e)}>
        <span className="mv-profile-title">{_("Profile")}</span>
        <button type="button" className={"mv-panel-btn mv-menu-toggle " + (exportOpen ? "active" : "")} title={_("Export")}
                onClick={() => this.setState({exportOpen: !exportOpen})}><i className="mv-icon mv-icon-export"></i></button>
        <button type="button" id="closeProfileContainer" className="mv-panel-btn" title={_("Close")}><i className="mv-icon mv-icon-close"></i></button>
      </div>

      {exportOpen ?
      <div className="mv-context-menu mv-export-menu">
        <div onClick={() => document.getElementById("potree_download_csv_icon").click()}>CSV</div>
        <div onClick={() => document.getElementById("potree_download_las_icon").click()}>LAS</div>
      </div> : ""}

      <div id="profile_draw_container" className="mv-profile-body">
        <svg id="profileSVG"></svg>
        <div id="profileCanvasContainer"></div>
        <div id="profileSelectionProperties" style={{display: "none"}}></div>

        <a id="potree_download_profile_ortho_link" href="#" download="profile.csv" style={{display: "none"}}><span id="potree_download_csv_icon"></span></a>
        <a id="potree_download_profile_link" href="#" download="profile.las" style={{display: "none"}}><span id="potree_download_las_icon"></span></a>
      </div>

      <div className="mv-profile-footer">
        <button type="button" id="potree_profile_rotate_cw" title={_("Rotate clockwise")}><i className="mv-icon mv-icon-rotatecw"></i></button>
        <button type="button" id="potree_profile_rotate_ccw" title={_("Rotate counterclockwise")}><i className="mv-icon mv-icon-rotateccw"></i></button>
        <button type="button" id="potree_profile_move_forward" title={_("Move forward")}><i className="mv-icon mv-icon-up"></i></button>
        <button type="button" id="potree_profile_move_backward" title={_("Move backward")}><i className="mv-icon mv-icon-down"></i></button>
      </div>

      <div className="mv-profile-resize-e" onPointerDown={e => this.handlePointerDown(e, true, false)}></div>
      <div className="mv-profile-resize-s" onPointerDown={e => this.handlePointerDown(e, false, true)}></div>
      <div className="mv-profile-resize-se" onPointerDown={e => this.handlePointerDown(e, true, true)}></div>
    </div>);
  }
}

export default ProfilePanel;
