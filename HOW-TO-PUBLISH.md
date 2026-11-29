# Publishing Fantasy Ticker (one time, about 10 minutes)

GitHub's computers build the Windows installer and both Mac versions for you. You never need Node.js, Python or a Mac.

## 1. Put the files on GitHub
1. Make a free account at github.com and sign in.
2. Click **+** (top right) -> **New repository**. Name it `fantasy-ticker`, choose **Public**, click **Create repository**.
   (Public is needed so installed copies can check for updates. Nothing private is in these files: your ESPN codes and teams never leave your own computer.)
3. On the empty repository page click **uploading an existing file**. Drag in everything from this folder: the files plus the `assets` folder. Click **Commit changes**.
4. The recipe lives in a hidden folder that browsers sometimes skip. Check that `.github/workflows/build.yml` appears in the file list. If it does not: **Add file -> Create new file**, type `.github/workflows/build.yml` as the name (typing the slashes makes the folders), paste in the contents of that file, and commit.

## 2. Build it
1. Open the **Actions** tab. If GitHub asks, click the green button that enables workflows.
2. Click **Build and publish the app** (left) -> **Run workflow** -> type `1.0.0` -> **Run workflow**.
3. Wait about 10-15 minutes. Three jobs run (Windows, Mac Apple chip, Mac Intel). Green check = done.
4. Click **Releases** (right side of the main page). It now holds:
   - `Fantasy-Ticker-Setup-1.0.0.exe` for Windows
   - `Fantasy-Ticker-1.0.0-mac-arm64.dmg` for newer Macs (Apple chip: M1, M2, M3...)
   - `Fantasy-Ticker-1.0.0-mac-x64.dmg` for older Intel Macs
5. **The link you give people is the Releases page.** They click the file for their computer.

If a job turns red, open it, copy the red error text and send it to me.

## 3. What your friends see
- **Windows:** double-click the .exe. Windows says "Windows protected your PC" because the app is not signed with a paid certificate. Click **More info -> Run anyway**. Setup opens by itself.
- **Mac:** open the .dmg, drag Fantasy Ticker to Applications. The first time, right-click the app -> **Open** -> **Open**. If the Mac says it is "damaged", open Terminal and run: `xattr -cr "/Applications/Fantasy Ticker.app"`
  The app lives in the menu bar (top of screen). Ctrl+Option+, opens Settings.

## 4. Sending an update later
1. On GitHub, open a file (for example `ticker.py`), click the pencil, paste the new version, commit. (Or **Add file -> Upload files**.)
2. **Actions -> Build and publish the app -> Run workflow**, type a higher number such as `1.0.1`.
3. **Windows copies update by themselves**: they download it quietly and it installs the next time the app is closed (or from the tray menu: Restart to update). Settings and teams are kept.
4. **Mac copies** show a notification and a tray item "Download the update". They download the new .dmg and drag it over the old app. Settings are kept. (Automatic Mac updates need Apple's paid developer program, $99 a year.)

## Where things are stored on each computer
Teams, ESPN codes and settings live in the app's own data folder (Windows: `%APPDATA%\Fantasy Ticker`, Mac: `~/Library/Application Support/Fantasy Ticker`), so installing an update never wipes them. If something goes wrong, `server.log` and `app.log` in that folder say why.
