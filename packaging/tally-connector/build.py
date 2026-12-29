"""Build the standalone Tally connector: a folder with yoraito-tally-mcp(.exe) and everything it needs, no Python.

    pip install -e ".[mcp]" pyinstaller
    python packaging/tally-connector/build.py [output folder, default dist/tally-connector]

YoraitoWork's installer ships this folder (YORAITO_TALLY_CONNECTOR_DIR). The build starts the finished program with an
empty PATH, against a made-up TallyPrime, and fails unless it lists its tools, reads that company, and refuses one that
is not open.
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PROGRAM = "yoraito-tally-mcp.exe" if os.name == "nt" else "yoraito-tally-mcp"
# Not only plain letters: names and currency signs have to survive the pipes whatever the system's code page is.
COMPANY = "Example Tr\u00e4ders \u0907\u0902\u0921\u093f\u092f\u093e - (from 1-Apr-24)"


class FakeTally(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-16-le")
        if "<TYPE>Company</TYPE>" in body:
            found = f'<COMPANY NAME="{COMPANY}"><BOOKSFROM TYPE="Date">20240401</BOOKSFROM><CURRENCYNAME>\u20b9</CURRENCYNAME></COMPANY>'
        else:
            found = '<GODOWN NAME="Main Location"><PARENT TYPE="String">Primary</PARENT></GODOWN>'
        answer = ("<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION>"
                  f"{found}</COLLECTION></DATA></BODY></ENVELOPE>").encode("utf-16-le")
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


def ask(program: Path, port: int, company: str, tool: str) -> tuple[list[str], str]:
    """Start the program, list its tools, call one, and return the tool names and the answer's text."""
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                     "clientInfo": {"name": "build-check", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
    ]
    with tempfile.TemporaryDirectory() as home:
        keep = {key: os.environ[key] for key in ("SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "HOME") if key in os.environ}
        env = {**keep, "PATH": "", "YORAITO_HOME": home, "YORAITO_TALLY_COMPANY": company,
               "YORAITO_TALLY_HOST": "127.0.0.1", "YORAITO_TALLY_PORT": str(port)}
        process = subprocess.Popen([str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, cwd=home)
        watchdog = threading.Timer(60, process.kill)
        watchdog.start()
        try:
            replies = {}
            for message in messages:
                process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode())
                process.stdin.flush()
                while message.get("id") and message["id"] not in replies:
                    line = process.stdout.readline()
                    if not line:
                        raise SystemExit(f"the connector stopped: {process.stderr.read().decode(errors='replace')[-2000:]}")
                    reply = json.loads(line)
                    replies[reply.get("id")] = reply
        finally:
            watchdog.cancel()
            process.stdin.close()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
    names = [entry["name"] for entry in replies[2]["result"]["tools"]]
    return names, " ".join(part.get("text", "") for part in replies[3]["result"]["content"])


def write_notices(folder: Path) -> None:
    """The licences that go with the folder: this project's, and each bundled package's own."""
    for name in ("LICENSE", "NOTICE"):
        shutil.copy2(ROOT / name, folder / name)
    wanted, seen = ["mcp", "httpx"], set()
    parts = []
    while wanted:
        name = wanted.pop()
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        try:
            package = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue  # an optional dependency, or one for another system
        for requirement in package.requires or []:
            if "extra ==" not in requirement:
                wanted.append("".join(c if c.isalnum() or c in "._-" else " " for c in requirement).split()[0])
        licence = package.metadata.get("License-Expression") or (package.metadata.get("License") or "").split("\n")[0]
        texts = [Path(str(package.locate_file(file))).read_text(encoding="utf-8", errors="replace")
                 for file in package.files or []
                 if file.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE"))]
        parts.append(f"{package.metadata['Name']} {package.version} ({licence or 'see below'})\n\n" + "\n".join(texts))
    python = Path(sys.base_prefix) / "LICENSE.txt"
    if python.exists():
        parts.append(f"Python {sys.version.split()[0]}\n\n" + python.read_text(encoding="utf-8", errors="replace"))
    (folder / "THIRD-PARTY-NOTICES.txt").write_text(("\n" + "=" * 100 + "\n").join(sorted(parts)), encoding="utf-8")


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "dist" / "tally-connector").resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; give a new folder.")
    with tempfile.TemporaryDirectory() as work:
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", f"{work}/dist",
                        "--workpath", f"{work}/build", str(HERE / "yoraito-tally-mcp.spec")], check=True, cwd=HERE)
        shutil.copytree(Path(work) / "dist" / "yoraito-tally-mcp", out, dirs_exist_ok=True)
    write_notices(out)

    server = HTTPServer(("127.0.0.1", 0), FakeTally)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    names, answer = ask(out / PROGRAM, port, COMPANY, "tally_godowns")
    if "tally_vouchers" not in names or "Main Location" not in answer:
        raise SystemExit(f"the connector did not answer as it should: {names} {answer}")
    _, companies = ask(out / PROGRAM, port, COMPANY, "tally_companies")
    if COMPANY not in companies or "\u20b9" not in companies:
        raise SystemExit(f"the list of companies did not come back as sent: {companies!r}")
    _, refusal = ask(out / PROGRAM, port, "Another Company", "tally_godowns")
    if "is not open in TallyPrime" not in refusal or COMPANY not in refusal:
        raise SystemExit(f"a company that is not open was not refused: {refusal}")
    server.shutdown()
    size = sum(file.stat().st_size for file in out.rglob("*") if file.is_file())
    print(f"Built and checked {out / PROGRAM} ({size / 1e6:.0f} MB in the folder, {len(names)} tools)")


if __name__ == "__main__":
    main()
