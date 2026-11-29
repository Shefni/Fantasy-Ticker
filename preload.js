// Lets the setup / settings page talk to the app (and only the things listed here).
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('tickerApp', {
  getDisplays: () => ipcRenderer.invoke('app:getDisplays'),
  getWindow: () => ipcRenderer.invoke('app:getWindow'),
  setWindow: (o) => ipcRenderer.invoke('app:setWindow', o),
  finish: () => ipcRenderer.invoke('app:finish'),
  closeSettings: () => ipcRenderer.invoke('app:closeSettings'),
  settingsSaved: () => ipcRenderer.invoke('app:settingsSaved'),
  signInEspn: () => ipcRenderer.invoke('app:signInEspn')
});
