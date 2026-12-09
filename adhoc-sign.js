// Mac only: gives the app Apple's free "local" signature before it goes into the disk image.
// Apple-chip Macs refuse to open an app with no signature at all (they call it "damaged").
const { execSync } = require('child_process');
const path = require('path');
exports.default = async function (context) {
  if (context.electronPlatformName !== 'darwin') return;
  const app = path.join(context.appOutDir, context.packager.appInfo.productFilename + '.app');
  execSync('codesign --force --deep --sign - "' + app + '"', { stdio: 'inherit' });
  execSync('codesign --verify --deep --verbose=1 "' + app + '"', { stdio: 'inherit' });
};
