"""Phase 1 spike: prove IceArchive can publish into IceTome (Grimmory) before building on it.

Runs in the IceArchive lab guest against the lab's shared Grimmory, never the owner's live IceTome:

    python spikes/icetome/spike.py --url http://<server>:6060 \
        --creds ~/.config/icearchive-spike/creds.json

What it checks, in order; it leaves behind nothing it added:

1. sign-in with the lab admin, and which Grimmory build answers;
2. upload of a generated EPUB through ``POST /api/v1/files/upload`` into the lab library, how
   the book appears (watcher or rescan) and what file name Grimmory gives it;
3. the round trip: the downloaded file is byte-identical to the upload;
4. a second upload of the same book is refused (409) rather than duplicated;
5. replace in place (``PUT /api/v1/books/{id}/content``): the same book ID serves the new
   edition; what a rescan does to the stored size and metadata;
6. access control: a member assigned to the library can read and download the book; a user
   without the library can't see, list or download it;
7. clean-up: the test book (with its file) and both test users are deleted, and the library's
   book count is back where it started.

Secrets: the admin password comes from a private file; the test users' passwords are random and
never written anywhere. The results file holds no secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ebooklib import epub

PREFIX = "icearchive-spike"
TITLE = "IceArchive Spike Yearbook 2025"


# ---------- HTTP ----------


class ApiError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


@dataclass
class Client:
    base: str
    token: str | None = None

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
        token: str | None = None,
    ) -> tuple[int, bytes]:
        if not path.startswith("/"):
            raise ValueError("path must start with /")
        req = urllib.request.Request(self.base + path, data=body, method=method)  # noqa: S310
        auth = token or self.token
        if auth:
            req.add_header("Authorization", f"Bearer {auth}")
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 (lab URL)
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            raise ApiError(exc.code, exc.read().decode("utf-8", "replace")) from None

    def json(self, method: str, path: str, data: Any = None, token: str | None = None) -> Any:
        body = None if data is None else json.dumps(data).encode()
        _, raw = self.request(method, path, body, "application/json" if body else None, token)
        return json.loads(raw) if raw.strip() else None

    def status(self, method: str, path: str, token: str | None = None) -> int:
        try:
            return self.request(method, path, token=token)[0]
        except ApiError as exc:
            return exc.status

    def login(self, username: str, password: str) -> str:
        out = self.json("POST", "/api/v1/auth/login", {"username": username, "password": password})
        return str(out["accessToken"])


def multipart(
    fields: dict[str, str], file_field: str, filename: str, data: bytes
) -> tuple[bytes, str]:
    """Encode a multipart/form-data body with text fields and one file."""
    boundary = f"----icearchive{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\nContent-Type: application/epub+zip\r\n\r\n'
        ).encode()
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# ---------- test books ----------


def make_epub(edition: int, out: Path) -> bytes:
    """A small synthetic yearbook EPUB. Editions differ in content and description, not identity."""
    book = epub.EpubBook()
    book.set_identifier("urn:uuid:6a1d1c2e-0000-4000-8000-1ce4a2c41000")
    book.set_title(TITLE)
    book.set_language("en")
    book.add_author("IceArchive")
    book.add_metadata("DC", "description", f"Spike edition {edition}")
    chapter = epub.EpubHtml(title="January", file_name="january.xhtml", lang="en")
    lines = "".join(
        f"<p><b>Alex Example</b> · 2025-01-0{d}: message {d} of edition {edition}.</p>"
        for d in range(1, 6)
    )
    redacted = "<p class='redacted'>[a message was removed here]</p>" if edition > 1 else ""
    if edition > 1:  # incompressible filler so the new edition's size clearly differs
        redacted += "".join(f"<p>{secrets.token_hex(64)}</p>" for _ in range(400))
    chapter.content = f"<h1>January 2025</h1>{lines}{redacted}"
    book.add_item(chapter)
    book.toc = [chapter]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", chapter]
    epub.write_epub(str(out), book)
    return out.read_bytes()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- the spike ----------


@dataclass
class Report:
    steps: list[dict[str, Any]] = field(default_factory=list)

    def add(self, step: str, ok: bool, **facts: Any) -> None:
        self.steps.append({"step": step, "ok": ok, **facts})
        mark = "PASS" if ok else "FAIL"
        detail = ", ".join(f"{k}={v}" for k, v in facts.items())
        print(f"{mark} {step}" + (f" — {detail}" if detail else ""), flush=True)

    @property
    def ok(self) -> bool:
        return all(s["ok"] for s in self.steps)


def find_book(api: Client, library_id: int, timeout: float = 120.0) -> tuple[dict[str, Any], float]:
    """Wait until the uploaded book shows up in the library; return it and the seconds it took."""
    start = time.monotonic()
    refreshed = False
    while time.monotonic() - start < timeout:
        books = api.json("GET", f"/api/v1/libraries/{library_id}/book") or []
        for b in books:
            if (b.get("metadata") or {}).get("title") == TITLE or b.get("title") == TITLE:
                return b, time.monotonic() - start
        if not refreshed and time.monotonic() - start > 15:
            api.request("PUT", f"/api/v1/libraries/{library_id}/refresh")
            refreshed = True
        time.sleep(2)
    raise TimeoutError("uploaded book never appeared")


def version_info(api: Client) -> Any:
    for path in ("/api/v1/version", "/api/v1/app/version", "/api/v1/settings/version"):
        try:
            return {"endpoint": path, "value": api.json("GET", path)}
        except (ApiError, json.JSONDecodeError):
            continue
    return None


def run(url: str, creds_path: Path, workdir: Path) -> Report:
    report = Report()
    creds = json.loads(creds_path.read_text())["grimmory36"]
    api = Client(url.rstrip("/"))
    api.token = api.login(creds["user"], creds["password"])
    report.add("sign-in as lab admin", True, version=version_info(api))

    libraries = api.json("GET", "/api/v1/libraries")
    library = libraries[0]
    library_id, path_id = int(library["id"]), int(library["paths"][0]["id"])
    before = len(api.json("GET", f"/api/v1/libraries/{library_id}/book") or [])
    report.add(
        "lab library found",
        True,
        library_id=library_id,
        watch=library.get("watch"),
        books_before=before,
        naming_pattern=library.get("fileNamingPattern"),
    )

    users: list[int] = []
    book_id: int | None = None
    try:
        v1 = make_epub(1, workdir / "edition1.epub")
        v2 = make_epub(2, workdir / "edition2.epub")

        body, ctype = multipart(
            {"libraryId": str(library_id), "pathId": str(path_id)},
            "file",
            f"{PREFIX}-2025.epub",
            v1,
        )
        status, _ = api.request("POST", "/api/v1/files/upload", body, ctype)
        report.add("upload edition 1", status in (200, 204), status=status, size=len(v1))

        book, seconds = find_book(api, library_id)
        book_id = int(book["id"])
        pf = book.get("primaryFile") or {}
        report.add(
            "book appears in the library",
            True,
            book_id=book_id,
            seconds=round(seconds, 1),
            file_name=pf.get("fileName"),
            sub_path=pf.get("fileSubPath"),
        )

        _, got = api.request("GET", f"/api/v1/books/{book_id}/download")
        report.add("download matches edition 1", sha(got) == sha(v1), sha256=sha(got)[:16])

        def stored() -> dict[str, Any]:
            b = api.json("GET", f"/api/v1/books/{book_id}")
            return {
                "size_kb": (b.get("primaryFile") or {}).get("fileSizeKb"),
                "description": (b.get("metadata") or {}).get("description"),
            }

        at_upload = stored()

        try:
            api.request("POST", "/api/v1/files/upload", body, ctype)
            report.add("duplicate upload refused", False, status="accepted")
        except ApiError as exc:
            report.add("duplicate upload refused", exc.status == 409, status=exc.status)

        status, _ = api.request(
            "PUT", f"/api/v1/books/{book_id}/content?bookType=EPUB", v2, "application/epub+zip"
        )
        _, got = api.request("GET", f"/api/v1/books/{book_id}/download")
        report.add(
            "replace in place serves edition 2",
            sha(got) == sha(v2),
            status=status,
            same_book_id=True,
            v1_kb=len(v1) // 1024,
            v2_kb=len(v2) // 1024,
        )
        after_replace = stored()
        api.request("PUT", f"/api/v1/libraries/{library_id}/refresh")
        time.sleep(15)
        after_rescan = stored()
        report.add(
            "rescan after replace keeps the book",
            len(api.json("GET", f"/api/v1/libraries/{library_id}/book") or []) == before + 1,
            at_upload=at_upload,
            after_replace=after_replace,
            after_rescan=after_rescan,
        )

        member_pw, outsider_pw = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
        for name, pw, libs in (
            ("member", member_pw, [library_id]),
            ("outsider", outsider_pw, []),
        ):
            api.json(
                "POST",
                "/api/v1/auth/register",
                {
                    "username": f"{PREFIX}-{name}",
                    "password": pw,
                    "name": f"Spike {name.title()}",
                    "email": f"{name}@example.net",
                    "permissionDownload": True,
                    "selectedLibraries": libs,
                },
            )
        for u in api.json("GET", "/api/v1/users"):
            if str(u.get("username", "")).startswith(PREFIX):
                users.append(int(u["id"]))
        member = api.login(f"{PREFIX}-member", member_pw)
        outsider = api.login(f"{PREFIX}-outsider", outsider_pw)

        def listed(token: str) -> bool:
            books = api.json("GET", "/api/v1/books?withDescription=false", token=token) or []
            return any(int(b["id"]) == book_id for b in books)

        m_get = api.status("GET", f"/api/v1/books/{book_id}", member)
        m_dl = api.status("GET", f"/api/v1/books/{book_id}/download", member)
        report.add(
            "member with the library can read and download",
            m_get == 200 and m_dl == 200 and listed(member),
            get=m_get,
            download=m_dl,
            listed=listed(member),
        )
        o_get = api.status("GET", f"/api/v1/books/{book_id}", outsider)
        o_dl = api.status("GET", f"/api/v1/books/{book_id}/download", outsider)
        o_libs = len(api.json("GET", "/api/v1/libraries", token=outsider) or [])
        report.add(
            "user without the library can't see it",
            o_get >= 400 and o_dl >= 400 and not listed(outsider) and o_libs == 0,
            get=o_get,
            download=o_dl,
            listed=listed(outsider),
            libraries_visible=o_libs,
        )
    finally:
        cleaned: dict[str, Any] = {}
        if book_id is not None:
            out = api.json("DELETE", f"/api/v1/books?ids={book_id}")
            cleaned["book_deleted"] = book_id in set((out or {}).get("deleted", []))
            cleaned["file_deletion_failed"] = (out or {}).get("failedFileDeletions", [])
        for uid in users:
            api.request("DELETE", f"/api/v1/users/{uid}")
        left = [
            u["username"]
            for u in api.json("GET", "/api/v1/users")
            if str(u.get("username", "")).startswith(PREFIX)
        ]
        after_count = len(api.json("GET", f"/api/v1/libraries/{library_id}/book") or [])
        report.add(
            "clean-up",
            not left and after_count == before and cleaned.get("book_deleted", False),
            users_deleted=len(users),
            users_left=len(left),
            books_after=after_count,
            **cleaned,
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="Grimmory base URL (the lab's, never live)")
    parser.add_argument("--creds", required=True, type=Path, help="labkit creds JSON (private)")
    parser.add_argument("--out", type=Path, default=Path("spike-results.json"))
    parser.add_argument("--workdir", type=Path, default=Path("/tmp/icearchive-spike"))  # noqa: S108
    args = parser.parse_args(argv)
    args.workdir.mkdir(parents=True, exist_ok=True)
    report = run(args.url, args.creds.expanduser(), args.workdir)
    args.out.write_text(json.dumps({"ok": report.ok, "steps": report.steps}, indent=2) + "\n")
    print("spike: " + ("PASS" if report.ok else "FAIL"))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
