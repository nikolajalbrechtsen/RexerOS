// The picture a VM shows in the demo, in place of the noVNC viewer.
export default class extends EventTarget {
  constructor(place) {
    super();
    const box = document.createElement("div"), title = document.createElement("strong"), text = document.createElement("p");
    box.className = "vmscreen";
    title.textContent = "The VM's screen is shown here";
    text.textContent = "On a real server you see and control the machine: install Windows or Linux, use the desktop, change the BIOS. The demo has no real VM.";
    box.append(title, text);
    place.append(box);
    this.timer = setTimeout(() => this.dispatchEvent(new Event("connect")), 300);
  }
  focus() {}
  sendCtrlAltDel() {}
  disconnect() { clearTimeout(this.timer); }
}
