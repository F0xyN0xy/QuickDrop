# QuickDrop

QuickDrop is a Windows desktop application for sending files and folders directly between computers on the same local network. It uses UDP broadcast for discovery and TCP for file transfers. No cloud account or relay server is involved.

## Features

- Discovers QuickDrop peers over IPv4 UDP broadcast.
- Identifies app instances independently of their computer names and expires devices that stop responding.
- Transfers multiple files, multiple folders, or mixed selections in one operation.
- Keeps selected top-level names and folder structures, resolving duplicate selected names with numbered suffixes.
- Requires approval on the receiving computer before accepting a transfer.
- Verifies the complete archive with SHA-256 and confirms successful extraction back to the sender.
- Avoids overwriting existing destination folders.
- Validates archive paths, rejects symbolic links and encrypted entries, and applies entry-count and expanded-size limits.
- Writes diagnostic logs to `%LOCALAPPDATA%\QuickDrop\quickdrop.log`.

## Requirements

- Windows 10 or Windows 11 on both computers.
- Python 3.10+ only when running from source or building.
- Both computers connected to the same trusted private Wi-Fi/LAN.
- Windows Defender Firewall must allow QuickDrop on **Private networks**.

## Run from source

```powershell
py quickdrop.py
```

No third-party packages are needed to run from source.

## Build the EXE and installer

1. Install Python 3.10 or newer.
2. Install **Inno Setup 7 or 6** to create the installer (the portable EXE can still be built without it).
3. Run `build_windows.bat`.

The script creates:

- Portable app: `dist\QuickDrop.exe`
- Windows installer: `dist\installer\QuickDrop-Setup.exe` (when Inno Setup 7 or 6 is installed)

The installer displays the licence before installation and also installs a copy of `LICENSE` in the application folder. The installer is per-user: it installs under `%LOCALAPPDATA%\Programs\QuickDrop`, adds a Start Menu shortcut, offers an optional desktop shortcut, and provides a normal Windows uninstaller. It does not require administrator rights.

Copy and install the same build on both computers because the transfer confirmation protocol must be compatible.

## Use

1. Start QuickDrop on both computers.
2. Wait for the other computer to appear under **Nearby devices**.
3. Select the receiving computer.
4. Add one or more files and folders to **Your transfer**.
5. Remove individual entries if needed, then click **Send items**.
6. Approve the incoming transfer on the receiving computer.
7. QuickDrop transfers, verifies, extracts, and confirms completion.

Default receive location: `%USERPROFILE%\Downloads\QuickDrop`.

Multiple selected files and folders are packaged into one transfer folder at the receiver. A single selected folder retains its own name as the destination folder.

## Network configuration

| Purpose | Protocol | Port |
|---|---|---:|
| Device discovery | UDP | 45872 |
| File/folder transfer | TCP | 45873 |

Allow these inbound ports through Windows Defender Firewall on **Private networks only**. Do not create public-network or internet port-forwarding rules. The installer does not silently change firewall settings; Windows may ask whether to allow QuickDrop when it first runs.

Discovery uses the IPv4 limited broadcast address. Some routers, guest networks, VPNs, managed networks, and Wi-Fi client-isolation settings block broadcast traffic.

## Current limitations

- Windows desktop UI only.
- IPv4 broadcast discovery; no multicast, subnet scanning, or manual-IP fallback yet.
- No transfer resume after a connection drops.
- No encryption or cryptographic sender authentication.
- One active outgoing transfer per application window.
- ZIP compression level 1 is a speed/size compromise and is not guaranteed to beat LocalSend for every workload.

## Security

Only accept transfers from computers you trust. SHA-256 detects corruption and verifies that the received archive matches the sender's declared digest; it does **not** authenticate the sender or provide confidentiality. Use a trusted private network and never expose ports 45872 or 45873 to the public internet.

The receiver checks archive paths before extraction, rejects symbolic links and encrypted entries, applies extraction limits, and extracts into a newly created destination folder.


## Licence

QuickDrop is provided under the custom **Personal, Non-Commercial, No-Derivatives Licence** in [LICENSE](LICENSE). It permits private, personal, non-commercial use only. Modification, reuse in other projects, redistribution, and commercial use are not permitted without prior written permission. This is a restrictive proprietary licence, not an open-source licence.
