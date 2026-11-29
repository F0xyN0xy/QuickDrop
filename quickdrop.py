from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import socket
import struct
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "QuickDrop"
DISCOVERY_PORT = 45872
TRANSFER_PORT = 45873
DISCOVERY_INTERVAL = 2.0
DEVICE_TIMEOUT = 12.0
MAX_HEADER = 64 * 1024
MAX_ARCHIVE_SIZE = 100 * 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 100_000
MAX_EXTRACTED_SIZE = 100 * 1024 * 1024 * 1024
BUFFER_SIZE = 1024 * 1024


def setup_logging() -> None:
    log_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=log_dir / "quickdrop.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s: %(message)s",
        encoding="utf-8",
    )


def safe_name(value: str) -> str:
    """Return a safe single Windows folder/file name."""
    value = str(value or "QuickDrop Transfer").replace("\\", "_").replace("/", "_")
    value = re.sub(r'[<>:"|?*\x00-\x1f]', "_", value).strip(" .")
    value = "_" + value if value.split(".")[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    } else value
    return (value or "QuickDrop Transfer")[:120]


def recv_exact(sock: socket.socket, amount: int) -> bytes:
    chunks = []
    remaining = amount
    while remaining:
        chunk = sock.recv(min(BUFFER_SIZE, remaining))
        if not chunk:
            raise ConnectionError("The connection closed unexpectedly.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def sha256_file(path: Path, progress=None) -> str:
    digest = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(BUFFER_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return digest.hexdigest()


def make_zip(items: list[Path], output: Path, progress=None) -> None:
    """Archive one or more files/folders without adding an extra wrapper level."""
    if not items:
        raise ValueError("Select at least one file or folder.")

    normalized = []
    seen_sources = set()
    for item in items:
        original = item.expanduser()
        if original.is_symlink():
            raise ValueError(f"Symbolic links cannot be sent: {item}")
        path = original.resolve()
        if not path.exists():
            raise FileNotFoundError(f"Selected item no longer exists: {item}")
        if not (path.is_file() or path.is_dir()):
            raise ValueError(f"Unsupported selected item: {item}")
        key = str(path).casefold()
        if key not in seen_sources:
            normalized.append(path)
            seen_sources.add(key)

    flatten_single_folder = len(normalized) == 1 and normalized[0].is_dir()
    roots = []
    used_names = set()
    for item in normalized:
        if flatten_single_folder:
            roots.append("")
            continue
        base = safe_name(item.name)
        candidate = base
        suffix = 2
        while candidate.casefold() in used_names:
            stem = Path(base).stem
            extension = Path(base).suffix if item.is_file() else ""
            candidate = safe_name(f"{stem} ({suffix}){extension}")
            suffix += 1
        used_names.add(candidate.casefold())
        roots.append(candidate)

    files = []
    for item in normalized:
        if item.is_file():
            files.append(item)
        else:
            for current_root, dirs, filenames in os.walk(item, followlinks=False):
                current = Path(current_root)
                dirs[:] = [name for name in dirs if not (current / name).is_symlink()]
                files.extend(
                    current / name for name in filenames
                    if not (current / name).is_symlink() and (current / name).is_file()
                )

    total = sum(path.stat().st_size for path in files)
    done = 0
    with zipfile.ZipFile(
        output, "w", compression=zipfile.ZIP_DEFLATED,
        compresslevel=1, allowZip64=True
    ) as archive:
        for item, archive_root in zip(normalized, roots):
            if item.is_file():
                archive.write(item, archive_root)
                done += item.stat().st_size
                if progress:
                    progress(done, total)
                continue

            if not flatten_single_folder:
                archive.write(item, archive_root.rstrip("/") + "/")

            for current_root, dirs, filenames in os.walk(item, followlinks=False):
                current = Path(current_root)
                dirs[:] = [name for name in dirs if not (current / name).is_symlink()]
                relative_dir = current.relative_to(item)
                archive_dir = Path(archive_root) / relative_dir
                if relative_dir != Path(".") and not flatten_single_folder:
                    archive.write(current, archive_dir.as_posix().rstrip("/") + "/")

                for filename in filenames:
                    source = current / filename
                    if source.is_symlink() or not source.is_file():
                        continue
                    relative = source.relative_to(item)
                    archive_name = (Path(archive_root) / relative).as_posix()
                    archive.write(source, archive_name)
                    done += source.stat().st_size
                    if progress:
                        progress(done, total)


def safe_extract(archive_path: Path, destination: Path) -> None:
    destination_resolved = destination.resolve()
    with zipfile.ZipFile(archive_path, "r") as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise ValueError(f"Archive contains too many entries ({len(entries):,}).")

        total_uncompressed = 0
        validated = []
        seen = set()
        for item in entries:
            raw = item.filename.replace("\\", "/")
            if not raw or raw.startswith("/") or raw.startswith("//"):
                raise ValueError(f"Unsafe path inside archive: {item.filename}")
            if re.match(r"^[A-Za-z]:", raw) or "\x00" in raw:
                raise ValueError(f"Unsafe path inside archive: {item.filename}")

            path = PurePosixPath(raw)
            parts = path.parts
            if any(part in ("", ".", "..") for part in parts):
                raise ValueError(f"Unsafe path inside archive: {item.filename}")
            if any(":" in part for part in parts):
                raise ValueError(f"Invalid Windows path inside archive: {item.filename}")
            if any(part.endswith((" ", ".")) for part in parts):
                raise ValueError(f"Invalid Windows path inside archive: {item.filename}")
            if any(part.split(".")[0].upper() in {
                "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10)),
            } for part in parts):
                raise ValueError(f"Reserved Windows filename in archive: {item.filename}")

            normalized = "/".join(parts).casefold()
            if normalized in seen:
                raise ValueError(f"Duplicate archive path: {item.filename}")
            seen.add(normalized)

            unix_mode = (item.external_attr >> 16) & 0xFFFF
            if (unix_mode & 0o170000) == 0o120000:
                raise ValueError(f"Symbolic links are not allowed: {item.filename}")
            if item.flag_bits & 0x1:
                raise ValueError("Encrypted ZIP entries are not supported.")

            total_uncompressed += item.file_size
            if total_uncompressed > MAX_EXTRACTED_SIZE:
                raise ValueError("Archive expands beyond the configured extraction limit.")

            target = (destination / Path(*parts)).resolve()
            if target != destination_resolved and destination_resolved not in target.parents:
                raise ValueError(f"Archive entry escapes destination: {item.filename}")
            validated.append((item, Path(*parts)))

        # Validate all paths and limits before writing any file.
        for item, relative_path in validated:
            target = destination / relative_path
            if item.is_dir() or item.filename.endswith(("/", "\\")):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item, "r") as source, target.open("xb") as output:
                shutil.copyfileobj(source, output, length=BUFFER_SIZE)


class QuickDropApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("QuickDrop")
        self.root.geometry("900x820")
        self.root.minsize(780, 700)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.hostname = socket.gethostname()
        self.instance_id = str(uuid.uuid4())
        self.devices = {}  # instance_id -> {name, ip, port, last_seen}
        self.visible_devices = []
        self.events = queue.Queue()
        self.running = True
        self.busy = False
        self.selected_items: list[Path] = []
        self.discovery_socket = None
        self.server_socket = None

        default_receive = Path.home() / "Downloads" / "QuickDrop"
        default_receive.mkdir(parents=True, exist_ok=True)
        self.receive_dir = tk.StringVar(value=str(default_receive))
        self.status = tk.StringVar(value="Starting local network discovery…")
        self.progress_text = tk.StringVar(value="Ready")
        self.progress_value = tk.DoubleVar(value=0)

        self._build_ui()
        threading.Thread(target=self._discovery_loop, daemon=True, name="Discovery").start()
        threading.Thread(target=self._server_loop, daemon=True, name="TransferServer").start()
        self.root.after(200, self._process_events)
        self.root.after(1000, self._refresh_devices)

    def _build_ui(self):
        # A compact, card-based dark interface with a single solid accent colour.
        self.root.configure(bg="#0d1220")
        outer = ttk.Frame(self.root, style="App.TFrame", padding=(22, 20))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer, style="App.TFrame")
        header.pack(fill="x", pady=(0, 18))
        brand = ttk.Frame(header, style="App.TFrame")
        brand.pack(side="left", fill="x", expand=True)
        mark = tk.Label(
            brand, text="Q", font=("Segoe UI", 18, "bold"),
            bg="#7289da", fg="#ffffff", width=2, height=1, padx=4, pady=4
        )
        mark.pack(side="left", padx=(0, 12))
        title_area = ttk.Frame(brand, style="App.TFrame")
        title_area.pack(side="left", fill="y")
        ttk.Label(title_area, text="QuickDrop", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_area, text="Fast, direct transfers on your local network",
            style="Muted.TLabel"
        ).pack(anchor="w", pady=(1, 0))
        ttk.Label(
            header, text="●  LOCAL NETWORK", style="Pill.TLabel"
        ).pack(side="right", anchor="center", padx=(8, 0))

        # Device card
        device_card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        device_card.pack(fill="both", expand=True, pady=(0, 12))
        device_heading = ttk.Frame(device_card, style="Card.TFrame")
        device_heading.pack(fill="x", pady=(0, 10))
        ttk.Label(
            device_heading, text="NEARBY DEVICES", style="Section.TLabel"
        ).pack(side="left")
        ttk.Button(
            device_heading, text="↻  Refresh", style="Secondary.TButton",
            command=self.refresh_discovery
        ).pack(side="right")
        device_frame = ttk.Frame(device_card, style="Card.TFrame")
        device_frame.pack(fill="both", expand=True)
        self.device_list = tk.Listbox(
            device_frame, height=6, font=("Segoe UI", 10),
            bg="#111827", fg="#e7ebf4", selectbackground="#34466f",
            selectforeground="#ffffff", relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground="#293246",
            highlightcolor="#7289da", activestyle="none",
            selectmode=tk.SINGLE
        )
        self.device_list.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(
            device_frame, orient="vertical", command=self.device_list.yview
        )
        scroll.pack(side="right", fill="y")
        self.device_list.configure(yscrollcommand=scroll.set)
        ttk.Label(
            device_card, text="Select a computer here, then choose what to send.",
            style="Hint.TLabel"
        ).pack(anchor="w", pady=(8, 0))

        # Transfer selection card
        send_card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        send_card.pack(fill="both", expand=True, pady=(0, 12))
        send_heading = ttk.Frame(send_card, style="Card.TFrame")
        send_heading.pack(fill="x", pady=(0, 10))
        ttk.Label(send_heading, text="YOUR TRANSFER", style="Section.TLabel").pack(side="left")
        ttk.Button(
            send_heading, text="+  Add files", style="Secondary.TButton",
            command=self.add_files
        ).pack(side="right")
        ttk.Button(
            send_heading, text="+  Add folder", style="Secondary.TButton",
            command=self.add_folder
        ).pack(side="right", padx=(0, 7))

        selection_frame = ttk.Frame(send_card, style="Card.TFrame")
        selection_frame.pack(fill="both", expand=True)
        self.selection_list = tk.Listbox(
            selection_frame, height=5, selectmode=tk.EXTENDED,
            font=("Segoe UI", 9), bg="#111827", fg="#e7ebf4",
            selectbackground="#34466f", selectforeground="#ffffff",
            relief="flat", borderwidth=0, highlightthickness=1,
            highlightbackground="#293246", highlightcolor="#7289da",
            activestyle="none"
        )
        self.selection_list.pack(side="left", fill="both", expand=True)
        selection_scroll = ttk.Scrollbar(
            selection_frame, orient="vertical", command=self.selection_list.yview
        )
        selection_scroll.pack(side="right", fill="y")
        self.selection_list.configure(yscrollcommand=selection_scroll.set)

        selection_controls = ttk.Frame(send_card, style="Card.TFrame")
        selection_controls.pack(fill="x", pady=(10, 0))
        ttk.Button(
            selection_controls, text="Remove selected", style="Secondary.TButton",
            command=self.remove_selected_items
        ).pack(side="left")
        ttk.Button(
            selection_controls, text="Clear", style="Secondary.TButton",
            command=self.clear_selected_items
        ).pack(side="left", padx=(7, 0))
        self.send_button = ttk.Button(
            selection_controls, text="Send items  →", style="Accent.TButton",
            command=self.send_selected
        )
        self.send_button.pack(side="right")

        # Receive destination and transfer status
        receive_card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        receive_card.pack(fill="x")
        ttk.Label(receive_card, text="RECEIVE LOCATION", style="Section.TLabel").pack(anchor="w")
        receive_row = ttk.Frame(receive_card, style="Card.TFrame")
        receive_row.pack(fill="x", pady=(8, 10))
        ttk.Entry(
            receive_row, textvariable=self.receive_dir, style="Dark.TEntry"
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            receive_row, text="Browse…", style="Secondary.TButton",
            command=self.choose_receive_dir
        ).pack(side="left", padx=(8, 0))

        progress_row = ttk.Frame(receive_card, style="Card.TFrame")
        progress_row.pack(fill="x")
        ttk.Label(
            progress_row, textvariable=self.progress_text, style="Hint.TLabel"
        ).pack(side="left")
        self.progress = ttk.Progressbar(
            receive_card, variable=self.progress_value, maximum=100,
            style="QuickDrop.Horizontal.TProgressbar"
        )
        self.progress.pack(fill="x", pady=(7, 8))
        ttk.Label(
            receive_card, textvariable=self.status, style="Status.TLabel",
            wraplength=760
        ).pack(anchor="w")

        ttk.Label(
            outer,
            text="Transfers stay on your LAN  •  Incoming files always require your approval",
            style="Footer.TLabel"
        ).pack(anchor="center", pady=(13, 0))
    def choose_receive_dir(self):
        selected = filedialog.askdirectory(
            initialdir=self.receive_dir.get() or str(Path.home())
        )
        if selected:
            self.receive_dir.set(selected)

    def refresh_discovery(self):
        self.devices.clear()
        self.visible_devices = []
        self.device_list.delete(0, tk.END)
        self.status.set("Searching for QuickDrop computers…")
        self.progress_text.set("Discovery refreshed")

    def _discovery_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.discovery_socket = sock
        try:
            # Do not enable SO_REUSEADDR here: on Windows it can let multiple
            # instances share the discovery port and receive packets unpredictably.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            # Critical: use the SAME bound socket for broadcast and replies.
            # Otherwise replies go to the sender's ephemeral source port.
            sock.bind(("", DISCOVERY_PORT))
            sock.settimeout(0.25)
            logging.info("UDP discovery listening/broadcasting on port %s", DISCOVERY_PORT)
        except OSError as exc:
            logging.exception("Could not initialize UDP discovery")
            self.events.put(("status", f"Discovery could not start: {exc}"))
            try:
                sock.close()
            except OSError:
                pass
            return

        last_broadcast = 0.0
        while self.running:
            now = time.monotonic()
            if now - last_broadcast >= DISCOVERY_INTERVAL:
                payload = json.dumps({
                    "type": "quickdrop_discover",
                    "name": self.hostname,
                    "instance_id": self.instance_id,
                    "port": TRANSFER_PORT,
                    "version": 2,
                }).encode("utf-8")
                try:
                    sock.sendto(payload, ("255.255.255.255", DISCOVERY_PORT))
                    logging.debug("Sent discovery broadcast")
                except OSError as exc:
                    logging.warning("Discovery broadcast failed: %s", exc)
                    self.events.put(("status", f"Discovery broadcast failed: {exc}"))
                last_broadcast = now

            try:
                data, address = sock.recvfrom(4096)
                message = json.loads(data.decode("utf-8"))
                kind = message.get("type")
                remote_id = str(message.get("instance_id", ""))
                if not remote_id or remote_id == self.instance_id:
                    continue

                if kind == "quickdrop_discover":
                    response = json.dumps({
                        "type": "quickdrop_device",
                        "name": self.hostname,
                        "instance_id": self.instance_id,
                        "port": TRANSFER_PORT,
                        "version": 2,
                    }).encode("utf-8")
                    sock.sendto(response, address)
                    logging.info("Replied to discovery from %s (%s)", message.get("name"), address[0])

                elif kind == "quickdrop_device":
                    name = safe_name(message.get("name", "Unknown PC"))
                    port = int(message.get("port", TRANSFER_PORT))
                    if not 1 <= port <= 65535:
                        continue
                    self.events.put(("device", {
                        "id": remote_id, "name": name, "ip": address[0],
                        "port": port, "last_seen": time.monotonic()
                    }))
            except socket.timeout:
                continue
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                if self.running:
                    logging.debug("Ignored invalid discovery packet: %s", exc)
                continue

        try:
            sock.close()
        except OSError:
            pass

    def _server_loop(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket = server
        try:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("", TRANSFER_PORT))
            server.listen(8)
            server.settimeout(0.5)
            logging.info("TCP transfer server listening on port %s", TRANSFER_PORT)
        except OSError as exc:
            logging.exception("Could not start TCP transfer server")
            self.events.put(("status", f"Transfer listener could not start on port {TRANSFER_PORT}: {exc}"))
            try:
                server.close()
            except OSError:
                pass
            return

        while self.running:
            try:
                conn, address = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_incoming, args=(conn, address),
                daemon=True, name=f"Receive-{address[0]}"
            ).start()
        try:
            server.close()
        except OSError:
            pass

    def _handle_incoming(self, conn: socket.socket, address):
        temp_path = None
        accepted = False
        try:
            with conn:
                conn.settimeout(20)
                raw_len = recv_exact(conn, 4)
                header_len = struct.unpack("!I", raw_len)[0]
                if header_len <= 0 or header_len > MAX_HEADER:
                    raise ValueError("Invalid transfer header.")
                metadata = json.loads(recv_exact(conn, header_len).decode("utf-8"))
                if metadata.get("type") != "quickdrop_archive":
                    raise ValueError("Unsupported transfer type.")

                folder_name = safe_name(metadata.get("folder_name", "QuickDrop Transfer"))
                item_count = int(metadata.get("item_count", 1))
                if not 1 <= item_count <= 10000:
                    raise ValueError("Invalid selected-item count.")
                size = int(metadata.get("size", -1))
                expected_hash = str(metadata.get("sha256", "")).lower()
                sender = safe_name(metadata.get("sender", address[0]))
                if size < 0 or size > MAX_ARCHIVE_SIZE:
                    raise ValueError("Invalid archive size.")
                if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
                    raise ValueError("Invalid SHA-256 metadata.")

                decision = threading.Event()
                answer = {"accepted": False, "receive_dir": None}
                self.events.put((
                    "incoming", (sender, folder_name, item_count, size, decision, answer)
                ))
                if not decision.wait(timeout=180):
                    conn.sendall(b"N")
                    return
                if not answer["accepted"]:
                    conn.sendall(b"N")
                    return

                receive_root = Path(answer["receive_dir"]).expanduser()
                receive_root.mkdir(parents=True, exist_ok=True)
                fd, temp_name = tempfile.mkstemp(
                    prefix="quickdrop_", suffix=".zip", dir=str(receive_root)
                )
                os.close(fd)
                temp_path = Path(temp_name)
                conn.sendall(b"Y")
                accepted = True
                conn.settimeout(90)

                digest = hashlib.sha256()
                received = 0
                with temp_path.open("wb") as output:
                    while received < size:
                        chunk = conn.recv(min(BUFFER_SIZE, size - received))
                        if not chunk:
                            raise ConnectionError("Sender disconnected during transfer.")
                        output.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                        self.events.put(("receive_progress", (received, size, sender)))

                if digest.hexdigest() != expected_hash:
                    raise ValueError("SHA-256 verification failed. The archive is incomplete or altered.")

                target = receive_root / folder_name
                suffix = 2
                while target.exists():
                    target = receive_root / f"{folder_name} ({suffix})"
                    suffix += 1
                target.mkdir(parents=True)
                try:
                    safe_extract(temp_path, target)
                except Exception:
                    shutil.rmtree(target, ignore_errors=True)
                    raise

                conn.sendall(b"R")  # Receiver confirms verified extraction to sender.
                self.events.put(("received", str(target)))
                logging.info("Received and extracted %s from %s", folder_name, address[0])

        except Exception as exc:
            logging.exception("Incoming transfer from %s failed", address[0])
            if accepted:
                try:
                    conn.sendall(b"E")
                except OSError:
                    pass
            self.events.put(("status", f"Incoming transfer failed: {exc}"))
        finally:
            if temp_path:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def add_files(self):
        selected = filedialog.askopenfilenames(title="Choose files to add")
        self._add_selected_paths(selected)

    def add_folder(self):
        while True:
            selected = filedialog.askdirectory(title="Choose a folder to add")
            if not selected:
                return
            self._add_selected_paths([selected])
            if not messagebox.askyesno(
                "Add another folder?",
                "Folder added. Would you like to add another folder?"
            ):
                return

    def _add_selected_paths(self, paths):
        added = 0
        existing = {str(path).casefold() for path in self.selected_items}
        for raw_path in paths:
            path = Path(raw_path).expanduser()
            if path.is_symlink():
                continue
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if not (resolved.is_file() or resolved.is_dir()):
                continue
            key = str(resolved).casefold()
            if key in existing:
                continue
            self.selected_items.append(resolved)
            existing.add(key)
            kind = "Folder" if resolved.is_dir() else "File"
            self.selection_list.insert(tk.END, f"{kind}: {resolved}")
            added += 1
        if added:
            self.status.set(f"Added {added} item(s) to the transfer list.")
        elif paths:
            self.status.set("No new valid items were added.")

    def remove_selected_items(self):
        for index in reversed(self.selection_list.curselection()):
            self.selection_list.delete(index)
            del self.selected_items[index]

    def clear_selected_items(self):
        self.selected_items.clear()
        self.selection_list.delete(0, tk.END)
        self.status.set("Transfer selection cleared.")

    def send_selected(self):
        if self.busy:
            return
        if not self.selected_items:
            messagebox.showinfo(
                "Nothing selected",
                "Add one or more files or folders before sending."
            )
            return
        selection = self.device_list.curselection()
        if not selection or selection[0] >= len(self.visible_devices):
            messagebox.showinfo("Select a computer", "Choose a discovered computer first.")
            return
        device_id = self.visible_devices[selection[0]]
        device = self.devices.get(device_id)
        if not device:
            messagebox.showwarning(
                "Device unavailable",
                "That computer is no longer available. Refresh discovery."
            )
            return

        items = list(self.selected_items)
        self.busy = True
        self.send_button.configure(state="disabled")
        threading.Thread(
            target=self._send_worker, args=(dict(device), items),
            daemon=True, name="SendTransfer"
        ).start()

    def _send_worker(self, device, items: list[Path]):
        name, ip, port = device["name"], device["ip"], device["port"]
        temp_path = None
        try:
            item_count = len(items)
            transfer_name = (
                safe_name(items[0].name)
                if item_count == 1 and items[0].is_dir()
                else "QuickDrop Transfer"
            )
            self.events.put((
                "status", f"Preparing {item_count} selected item(s) for {name}…"
            ))
            fd, temp_name = tempfile.mkstemp(prefix="quickdrop_send_", suffix=".zip")
            os.close(fd)
            temp_path = Path(temp_name)

            def zip_progress(done, total):
                percent = 100 if total == 0 else done / total * 100
                self.events.put((
                    "progress", (percent, f"Creating ZIP: {done:,} / {total:,} bytes")
                ))

            make_zip(items, temp_path, zip_progress)
            self.events.put(("progress", (100, "Calculating SHA-256…")))
            digest = sha256_file(temp_path)
            size = temp_path.stat().st_size
            metadata = json.dumps({
                "type": "quickdrop_archive",
                "filename": transfer_name + ".zip",
                "folder_name": transfer_name,
                "item_count": item_count,
                "size": size,
                "sha256": digest,
                "sender": self.hostname,
            }).encode("utf-8")
            if len(metadata) > MAX_HEADER:
                raise ValueError("Transfer metadata is too large.")

            self.events.put(("status", f"Connecting to {name} ({ip})…"))
            with socket.create_connection((ip, port), timeout=15) as conn:
                conn.settimeout(300)
                conn.sendall(struct.pack("!I", len(metadata)) + metadata)
                response = recv_exact(conn, 1)
                if response != b"Y":
                    raise RuntimeError(f"{name} declined the transfer or did not respond.")

                self.events.put(("progress", (0, f"Transferring {size:,} bytes to {name}…")))
                sent = 0
                started = time.monotonic()
                with temp_path.open("rb") as stream:
                    while True:
                        chunk = stream.read(BUFFER_SIZE)
                        if not chunk:
                            break
                        conn.sendall(chunk)
                        sent += len(chunk)
                        elapsed = max(time.monotonic() - started, 0.001)
                        speed = sent / elapsed
                        percent = 100 if size == 0 else sent / size * 100
                        remaining = (size - sent) / speed if speed > 0 else 0
                        self.events.put(("progress", (
                            percent,
                            f"Sending: {sent:,} / {size:,} bytes  •  "
                            f"{speed / 1024 / 1024:.1f} MB/s  •  {remaining:.0f}s left"
                        )))

                result = recv_exact(conn, 1)
                if result != b"R":
                    raise RuntimeError(
                        f"{name} received the archive but could not verify/extract it. "
                        "Check the receiver's error message."
                    )

            self.events.put(("progress", (100, "Transfer verified")))
            self.events.put(("status", f"Transfer completed and verified on {name}."))
        except Exception as exc:
            logging.exception("Sending selected items to %s failed", ip)
            self.events.put(("status", f"Send failed: {exc}"))
        finally:
            if temp_path:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.events.put(("send_done", None))

    def _process_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "device":
                    device_id = payload["id"]
                    self.devices[device_id] = {
                        "name": payload["name"], "ip": payload["ip"],
                        "port": payload["port"], "last_seen": payload["last_seen"]
                    }
                elif kind == "status":
                    self.status.set(payload)
                elif kind == "progress":
                    value, label = payload
                    self.progress_value.set(value)
                    self.progress_text.set(label)
                elif kind == "receive_progress":
                    received, total, sender = payload
                    percent = 100 if total == 0 else received / total * 100
                    self.progress_value.set(percent)
                    self.progress_text.set(f"Receiving from {sender}: {received:,} / {total:,} bytes")
                elif kind == "incoming":
                    sender, folder_name, item_count, size, decision, answer = payload
                    item_label = "item" if item_count == 1 else "items"
                    accepted = messagebox.askyesno(
                        "Incoming QuickDrop transfer",
                        f"{sender} wants to send {item_count} {item_label}.\n\n"
                        f"Destination folder: {folder_name}\n\n"
                        f"Compressed size: {size / 1024 / 1024:.1f} MB\n\n"
                        "Accept, verify and automatically extract the contents?"
                    )
                    answer["accepted"] = accepted
                    answer["receive_dir"] = self.receive_dir.get() if accepted else None
                    decision.set()
                    self.status.set("Receiving transfer…" if accepted else "Incoming transfer declined.")
                elif kind == "received":
                    self.progress_value.set(100)
                    self.progress_text.set("Transfer received and verified")
                    self.status.set(f"Extracted successfully to: {payload}")
                    messagebox.showinfo(
                        "QuickDrop", f"Transfer received and verified.\n\nExtracted to:\n{payload}"
                    )
                elif kind == "send_done":
                    self.busy = False
                    self.send_button.configure(state="normal")
        except queue.Empty:
            pass
        if self.running:
            self.root.after(200, self._process_events)

    def _refresh_devices(self):
        if not self.running:
            return
        now = time.monotonic()
        expired = [
            device_id for device_id, device in self.devices.items()
            if now - device["last_seen"] > DEVICE_TIMEOUT
        ]
        for device_id in expired:
            self.devices.pop(device_id, None)

        selected_id = None
        selection = self.device_list.curselection()
        if selection and selection[0] < len(self.visible_devices):
            selected_id = self.visible_devices[selection[0]]

        self.visible_devices = sorted(
            self.devices,
            key=lambda device_id: (
                self.devices[device_id]["name"].casefold(),
                self.devices[device_id]["ip"]
            )
        )
        self.device_list.delete(0, tk.END)
        for device_id in self.visible_devices:
            device = self.devices[device_id]
            self.device_list.insert(
                tk.END, f'{device["name"]}    —    {device["ip"]}'
            )
        if selected_id in self.visible_devices:
            self.device_list.selection_set(self.visible_devices.index(selected_id))

        if self.running:
            self.root.after(1000, self._refresh_devices)

    def close(self):
        self.running = False
        for sock in (self.discovery_socket, self.server_socket):
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
        self.root.destroy()


def main():
    setup_logging()
    root = tk.Tk()
    try:
        style = ttk.Style()
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("App.TFrame", background="#0d1220")
        style.configure("Card.TFrame", background="#171f30", relief="flat")
        style.configure(
            "Title.TLabel", background="#0d1220", foreground="#f4f6fb",
            font=("Segoe UI", 23, "bold")
        )
        style.configure(
            "Muted.TLabel", background="#0d1220", foreground="#9aa6bd",
            font=("Segoe UI", 9)
        )
        style.configure(
            "Section.TLabel", background="#171f30", foreground="#dce3f2",
            font=("Segoe UI", 9, "bold")
        )
        style.configure(
            "Hint.TLabel", background="#171f30", foreground="#8996ad",
            font=("Segoe UI", 8)
        )
        style.configure(
            "Footer.TLabel", background="#0d1220", foreground="#78859c",
            font=("Segoe UI", 8)
        )
        style.configure(
            "Status.TLabel", background="#171f30", foreground="#b7c3d8",
            font=("Segoe UI", 9)
        )
        style.configure(
            "Pill.TLabel", background="#1c2d31", foreground="#91d8c0",
            padding=(10, 6), font=("Segoe UI", 8, "bold")
        )
        style.configure(
            "TButton", font=("Segoe UI", 9), padding=(11, 7),
            background="#263248", foreground="#e7ebf4", borderwidth=0
        )
        style.map(
            "TButton",
            background=[("active", "#35445f"), ("disabled", "#202a3b")],
            foreground=[("disabled", "#748096")]
        )
        style.configure(
            "Secondary.TButton", font=("Segoe UI", 9), padding=(10, 6),
            background="#263248", foreground="#dce3f2", borderwidth=0
        )
        style.map(
            "Secondary.TButton",
            background=[("active", "#35445f"), ("disabled", "#202a3b")]
        )
        style.configure(
            "Accent.TButton", font=("Segoe UI", 9, "bold"), padding=(16, 8),
            background="#7289da", foreground="#ffffff", borderwidth=0
        )
        style.map(
            "Accent.TButton",
            background=[("active", "#8499e5"), ("disabled", "#3b4662")],
            foreground=[("disabled", "#a4acc0")]
        )
        style.configure(
            "Dark.TEntry", fieldbackground="#111827", foreground="#e7ebf4",
            insertcolor="#ffffff", bordercolor="#293246", padding=8
        )
        style.configure(
            "QuickDrop.Horizontal.TProgressbar",
            troughcolor="#263248", background="#72c7ad",
            bordercolor="#263248", lightcolor="#72c7ad", darkcolor="#72c7ad"
        )
    except tk.TclError:
        pass
    QuickDropApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
