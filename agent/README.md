# SmartFox Den for Windows

Backs up a whole PC to a drive or network share. Installed with the setup program, it runs as a Windows service,
so it works when nobody is signed in and copies files that are open.

| File | What it is |
| --- | --- |
| `smartfox_den.py` | The app: backup engine, service, window, alerts, dashboard link |
| `den_update.py` | Checks the signature on an update before anything is run |
| `den.spec`, `setup.nsi` | Build the program and its setup |
| `release.py` | Signs a release |
| `tests/` | Run on every push, most of them on real Windows |

## Put out a new version

1. Change `VERSION` in `smartfox_den.py` and push to `main`.
2. GitHub tests it on Windows and, if everything passes, makes a **draft** release. It takes about 10 minutes.
3. Download the setup program from the draft and sign it on your own computer:
   `python release.py sign den-signing.key SmartFox-Den-Setup-1.4.0.exe`
4. Add `update.json` to the draft and publish it. Within 15 minutes the dashboard offers the update.
5. Update one PC first, check that its next backup works, then press **Update all**.

**The signing key** can install software on every client PC. Keep it in a password manager and nowhere else: not on
GitHub, not in the dashboard, not on a client's PC. If it is lost, PCs need the next version installed by hand.

## Good to know

- The backup can be one compressed, encrypted file (`<computer>.den`). A power cut or lost connection cannot damage what
  was saved: the next backup goes on from the last save, at most ten minutes back. How it works is at the top of `den_file.py`.
  It needs a drive formatted as NTFS or exFAT, because FAT32 cannot hold files over 4 GB.
- Once a week a random set of files is restored and checked. The names of bad ones are only in `logs` inside the backup.
- To go back to an earlier version, use **Restore files** in the dashboard, or `restore --when` with the name of a log.
  Files that were added after that moment come along, because the backup cannot tell them apart.
- Drive letters such as `Z:` for a NAS belong to one person's Windows sign-in, and the service cannot see them. The window
  swaps them for the real address, such as `\\nas\backups`, and asks for the user name and password of the NAS.
- Settings are in `C:\ProgramData\SmartFox Den`, and only administrators can change them. Uninstalling keeps them, and the backups.
- A local backup folder can only be opened by administrators, because it holds every user's files.
- Open files are copied from a Windows snapshot, as they were at that moment. For a database that is like a power cut:
  usually fine, but also keep the program's own backups.
- If a backup finds that a large share of personal files were changed, removed or renamed, it warns you and stops
  deleting old versions until someone says the changes were expected, and for 7 days after that.
