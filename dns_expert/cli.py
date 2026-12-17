"""Interactive CLI and Command Runner for DNS-Expert."""

import argparse
import os
import select
import sys
from typing import Any, Dict, List, Optional

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

from dns_expert.config import CHAT_MODEL, DB_PATH, DEFAULT_DATA_DIR, SUPPORTED_VENDORS
from dns_expert.knowledge.db import KnowledgeDB
from dns_expert.knowledge.search import HybridSearchEngine
from dns_expert.ollama_client import OllamaClient, OllamaError
from dns_expert.prompt import build_rag_prompt
from dns_expert.utils import (
    HAS_RICH,
    console,
    detect_input_type,
    print_banner,
    render_markdown,
    render_sources,
)


class DNSExpertCLI:
    def __init__(self, model: Optional[str] = None, db_path: Optional[str] = None):
        self.db = KnowledgeDB(db_path=db_path)
        self.client = OllamaClient(model=model or CHAT_MODEL)
        self.search_engine = HybridSearchEngine(db=self.db, ollama_client=self.client)
        self.history: List[Dict[str, str]] = []
        self.last_sources: List[Dict[str, Any]] = []
        self.active_vendor: Optional[str] = None
        self.active_source_type: Optional[str] = None

        if not self.client.check_health():
            print(f"[!] Warning: Unable to connect to Ollama at {self.client.host}.")
            print("    Make sure Ollama is running (ollama serve or Ollama desktop app).\n")

    def _expand_meeting_query(self, query: str) -> str:
        """Rewrite 'most recent / latest IETF meeting' to include the actual meeting number."""
        import re
        lower = query.lower()
        temporal = ('most recent', 'latest', 'current', 'last ietf', 'newest')
        meeting_words = ('ietf', 'meeting', 'dnsop meeting', 'wg meeting')
        if any(m in lower for m in meeting_words) and any(t in lower for t in temporal):
            try:
                stats = self.db.get_stats()
                # Find highest meeting number from source breakdown
                import sqlite3 as _sq
                con = _sq.connect(str(self.db.db_path))
                row = con.execute("""
                    SELECT MAX(CAST(SUBSTR(source_id, 9,
                        INSTR(SUBSTR(source_id, 9), '/') - 1) AS INTEGER))
                    FROM documents WHERE source_type = 'meeting'
                """).fetchone()
                con.close()
                if row and row[0]:
                    num = int(row[0])
                    # Append meeting number so BM25 + vector search can find it
                    return f"{query} IETF {num}"
            except Exception:
                pass
        return query

    def run_repl(self) -> None:
        best_model = self.client.get_best_available_model()
        db_stats = self.db.get_stats()
        print_banner(best_model, db_stats)

        session = None
        if HAS_PROMPT_TOOLKIT:
            history_file = DEFAULT_DATA_DIR / "history.txt"
            history_file.parent.mkdir(parents=True, exist_ok=True)
            session = PromptSession(
                history=FileHistory(str(history_file)),
                auto_suggest=AutoSuggestFromHistory(),
            )

        while True:
            try:
                prompt_prefix = "dns-expert"
                if self.active_vendor:
                    prompt_prefix += f"[{self.active_vendor}]"
                elif self.active_source_type:
                    prompt_prefix += f"[{self.active_source_type}]"
                prompt_str = f"{prompt_prefix}> "

                if session:
                    user_input = session.prompt(prompt_str).strip()
                else:
                    user_input = input(prompt_str).strip()

                if not user_input:
                    continue

                if user_input.startswith("/"):
                    if not self._handle_slash_command(user_input):
                        break
                    continue

                self.query(user_input)

            except (KeyboardInterrupt, EOFError):
                print("\nGoodbye!")
                break

    def query(
        self,
        user_query: str,
        diagnostic_input: Optional[str] = None,
        source_type: Optional[str] = None,
        vendor: Optional[str] = None,
        show_citations: bool = False,
    ) -> None:
        src_type = source_type or self.active_source_type
        vend = vendor or self.active_vendor

        if HAS_RICH and console:
            console.print(f"\n[dim]Searching DNS knowledge base...[/dim]")

        # Rewrite temporal IETF meeting references before searching.
        # "most recent / latest / current IETF meeting" won't match IETF 127
        # by vector similarity — inject the actual meeting number so the
        # search engine can find the right chunks.
        search_query = self._expand_meeting_query(user_query)

        # 1. Retrieve relevant chunks
        try:
            chunks = self.search_engine.search(
                query=search_query,
                top_k=6,
                source_type=src_type,
                vendor=vend,
            )
            self.last_sources = chunks
        except Exception:
            chunks = []
            self.last_sources = []

        # 2. Assemble RAG prompt
        messages = build_rag_prompt(
            user_query=user_query,
            retrieved_chunks=chunks,
            conversation_history=self.history,
            diagnostic_context=diagnostic_input,
        )

        # 3. Stream model response
        if HAS_RICH and console:
            console.print(f"[bold green]DNS-Expert:[/bold green]")
        else:
            print("\nDNS-Expert:")

        response_chunks = []
        try:
            for token in self.client.chat_stream(messages):
                sys.stdout.write(token)
                sys.stdout.flush()
                response_chunks.append(token)
            print("\n")
        except OllamaError as e:
            print(f"\n[Error communicating with Ollama: {e}]\n")
            return

        full_response = "".join(response_chunks)

        # Update conversation history
        self.history.append({"role": "user", "content": user_query})
        self.history.append({"role": "assistant", "content": full_response})

        if show_citations and self.last_sources:
            render_sources(self.last_sources)

    def _handle_slash_command(self, cmd_line: str) -> bool:
        parts = cmd_line.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ["/quit", "/exit", "/q"]:
            print("Goodbye!")
            return False

        elif cmd in ["/help", "/h", "/?"]:
            self._print_help()

        elif cmd == "/clear":
            self.history.clear()
            print("[+] Conversation history cleared.")

        elif cmd == "/sources":
            if self.last_sources:
                render_sources(self.last_sources)
            else:
                print("[!] No sources available from last query.")

        elif cmd == "/stats":
            stats = self.db.get_stats()
            print(f"\n=== Knowledge Base Statistics ===")
            print(f"Database: {stats['db_path']} ({stats['size_mb']} MB)")
            print(f"Total Chunks: {stats['total_chunks']}")
            print(f"With Embeddings: {stats['chunks_with_embeddings']}")
            print(f"Source Breakdown: {stats['by_source']}")
            print(f"Vendor Breakdown: {stats['by_vendor']}")
            print("=================================\n")

        elif cmd == "/vendor":
            if not args:
                print(f"Active vendor filter: {self.active_vendor or 'None'}")
                print(f"Supported vendors: {', '.join(SUPPORTED_VENDORS)}")
                print("Usage: /vendor <name> or /vendor all")
            else:
                vend = args[0].lower()
                if vend in ["all", "none", "clear", "reset"]:
                    self.active_vendor = None
                    self.active_source_type = None
                    print("[+] Reset vendor and source filters to ALL.")
                elif vend in SUPPORTED_VENDORS:
                    self.active_vendor = vend
                    self.active_source_type = "vendor_doc"
                    print(f"[+] Knowledge retrieval restricted to: {vend.upper()}")
                else:
                    print(f"[!] Unknown vendor '{vend}'. Options: {', '.join(SUPPORTED_VENDORS)}")

        elif cmd == "/rfc":
            if not args:
                print("Usage: /rfc <number> (e.g. /rfc 1035, /rfc 8484)")
            else:
                rfc_num = args[0].replace("rfc", "").strip()
                self.query(
                    f"Explain RFC {rfc_num} and summarize its key protocol specifications and requirements.",
                    source_type="rfc",
                    show_citations=True,
                )

        elif cmd == "/model":
            if not args:
                installed = self.client.list_models()
                print(f"Current Model: {self.client.model}")
                print(f"Available in Ollama: {', '.join(installed)}")
                print("Usage: /model <model_name>")
            else:
                new_model = args[0]
                self.client.model = new_model
                print(f"[+] Active model switched to: {new_model}")

        else:
            print(f"[!] Unknown command: {cmd}. Type /help for available commands.")

        return True

    def _print_help(self) -> None:
        help_text = """
[bold cyan]DNS-Expert Commands & Shortcuts:[/bold cyan]
  [bold yellow]/rfc <num>[/bold yellow]         Query specific RFC (e.g. /rfc 8484, /rfc 1035)
  [bold yellow]/vendor <name>[/bold yellow]     Restrict search to vendor (bind9, unbound, powerdns, etc.)
  [bold yellow]/vendor all[/bold yellow]        Clear vendor restrictions
  [bold yellow]/sources[/bold yellow]           Show citations and retrieved sources for last response
  [bold yellow]/model <name>[/bold yellow]      Switch active Ollama model
  [bold yellow]/stats[/bold yellow]             Show indexed chunks and database statistics
  [bold yellow]/clear[/bold yellow]             Reset conversation history
  [bold yellow]/help[/bold yellow]              Show this help menu
  [bold yellow]/quit[/bold yellow]              Exit DNS-Expert

Run [bold yellow]dns-expert update[/bold yellow] from your shell to download the latest knowledge base.
"""
        if HAS_RICH and console:
            console.print(help_text)
        else:
            print(help_text)


RELEASE_URL = "https://github.com/brettcarr99/dns-expert-model/releases/latest/download/dns_knowledge.dat"
REPO_API_URL = "https://api.github.com/repos/brettcarr99/dns-expert-model/releases/latest"


def _get_release_assets():
    """Return sorted list of (name, download_url) for the latest release assets."""
    import json as _json
    import urllib.request as _req
    r = _req.Request(REPO_API_URL, headers={"User-Agent": "dns-expert-update"})
    with _req.urlopen(r, timeout=15) as resp:
        data = _json.loads(resp.read().decode())
    return [(a["name"], a["browser_download_url"]) for a in data.get("assets", [])]


def cmd_update(force: bool = False) -> None:
    """Download the latest dns_knowledge.dat from GitHub Releases and install it."""
    import shutil
    import tempfile
    import urllib.request
    from pathlib import Path
    from dns_expert.knowledge.crypto import decrypt_file

    dat_path = DEFAULT_DATA_DIR / "dns_knowledge.dat"
    db_path  = DEFAULT_DATA_DIR / "dns_knowledge.db"
    DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Snapshot current chunk count
    chunks_before = 0
    if db_path.exists():
        try:
            from dns_expert.knowledge.db import KnowledgeDB
            chunks_before = KnowledgeDB(db_path=db_path).get_stats()["total_chunks"]
        except Exception:
            pass

    # Discover release assets — detect multi-part vs single-file layout
    try:
        assets = _get_release_assets()
    except Exception as e:
        print(f"[!] Failed to query release assets: {e}")
        sys.exit(1)

    part_assets = sorted(
        [(name, url) for name, url in assets if name.startswith("dns_knowledge.dat.part")],
        key=lambda x: x[0],
    )
    single_asset = next(((name, url) for name, url in assets if name == "dns_knowledge.dat"), None)

    if part_assets:
        mode = "multi"
    elif single_asset:
        mode = "single"
    else:
        print("[!] No dns_knowledge.dat or dns_knowledge.dat.part* assets found in latest release.")
        print(f"    Check: https://github.com/brettcarr99/dns-expert-model/releases/latest")
        sys.exit(1)

    print("DNS-Expert Knowledge Base Update")
    print("=" * 40)
    if mode == "multi":
        print(f"Mode   : multi-part ({len(part_assets)} parts)")
        for name, url in part_assets:
            print(f"  {name}")
    else:
        assert single_asset is not None
        print(f"Source : {single_asset[1]}")
    print(f"Target : {db_path}")
    if chunks_before:
        print(f"Current: {chunks_before:,} chunks")
    print()

    tmp_parts = []
    download_path = None
    try:
        def _progress(block_num, block_size, total_size, label=""):
            if total_size > 0:
                pct = min(100, block_num * block_size * 100 // total_size)
                mb_done  = block_num * block_size // (1024 * 1024)
                mb_total = total_size // (1024 * 1024)
                print(f"\r  {label}{pct}% ({mb_done} MB / {mb_total} MB)   ", end="", flush=True)

        if mode == "multi":
            for i, (name, url) in enumerate(part_assets, 1):
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".dat.p{i}")
                tmp.close()
                tmp_parts.append(Path(tmp.name))
                label = f"part {i}/{len(part_assets)}: "
                print(f"Downloading {name}...", flush=True)
                urllib.request.urlretrieve(url, tmp.name,
                                           reporthook=lambda b, bs, ts, lbl=label: _progress(b, bs, ts, lbl))
                mb = Path(tmp.name).stat().st_size / (1024 * 1024)
                print(f"\r  part {i}/{len(part_assets)}: {mb:.0f} MB downloaded.                       ")

            print("Concatenating parts...", flush=True)
            tmp_combined = tempfile.NamedTemporaryFile(delete=False, suffix=".dat")
            tmp_combined.close()
            download_path = Path(tmp_combined.name)
            with open(download_path, "wb") as out_f:
                for part_path in tmp_parts:
                    with open(part_path, "rb") as pf:
                        shutil.copyfileobj(pf, out_f)
            for p in tmp_parts:
                p.unlink(missing_ok=True)
            tmp_parts = []
            print("  Concatenation complete.")
        else:
            assert single_asset is not None
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".dat")
            tmp.close()
            download_path = Path(tmp.name)
            print("Downloading latest knowledge vault...", flush=True)
            urllib.request.urlretrieve(single_asset[1], tmp.name, reporthook=_progress)
            print("\r  Download complete.                          ")

        # Decrypt
        print("Decrypting...", flush=True)
        decrypt_file(input_file=download_path, output_file=db_path)

        # Swap dat file into place
        shutil.move(str(download_path), str(dat_path))
        download_path = None

    except Exception as e:
        for p in tmp_parts:
            p.unlink(missing_ok=True)
        if download_path and download_path.exists():
            download_path.unlink(missing_ok=True)
        print(f"\n[!] Update failed: {e}")
        print(f"    Manual download: https://github.com/brettcarr99/dns-expert-model/releases/latest")
        sys.exit(1)

    # Report
    chunks_after = 0
    try:
        from dns_expert.knowledge.db import KnowledgeDB
        chunks_after = KnowledgeDB(db_path=db_path).get_stats()["total_chunks"]
    except Exception:
        pass

    print()
    print("=" * 40)
    print(f"✓ Update complete.")
    if chunks_before and chunks_after:
        delta = chunks_after - chunks_before
        sign  = "+" if delta >= 0 else ""
        print(f"  Chunks: {chunks_before:,} → {chunks_after:,}  ({sign}{delta:,})")
    elif chunks_after:
        print(f"  Chunks: {chunks_after:,}")
    print("=" * 40)


def main() -> None:
    parser = argparse.ArgumentParser(description="DNS-Expert: Local AI Assistant for DNS Engineers")
    parser.add_argument("subcommand", nargs="?", choices=["chat", "ask", "debug", "rfc", "stats", "update"], default="chat", help="Subcommand to run")
    parser.add_argument("query_text", nargs="*", help="Query text or RFC number")
    parser.add_argument("--model", "-m", type=str, default=None, help="Ollama model name to use")
    parser.add_argument("--db", type=str, default=None, help="Path to knowledge database")
    parser.add_argument("--vendor", "-v", type=str, default=None, help="Filter search by vendor")
    parser.add_argument("--citations", "-c", action="store_true", help="Display retrieved source citations")

    args = parser.parse_args()
    cli = DNSExpertCLI(model=args.model, db_path=args.db)

    piped_input = None
    if not sys.stdin.isatty():
        try:
            rlist, _, _ = select.select([sys.stdin], [], [], 0.05)
            if rlist:
                piped_input = sys.stdin.read().strip()
        except Exception:
            pass

    if args.subcommand == "chat" and not piped_input:
        cli.run_repl()

    elif args.subcommand == "ask" or (args.subcommand == "chat" and piped_input):
        q = " ".join(args.query_text) if args.query_text else "Analyze and explain the provided input."
        cli.query(user_query=q, diagnostic_input=piped_input, vendor=args.vendor, show_citations=args.citations)

    elif args.subcommand == "debug":
        if not piped_input and not sys.stdin.isatty():
            try:
                piped_input = sys.stdin.read().strip()
            except Exception:
                pass
        q = " ".join(args.query_text) if args.query_text else "Diagnose this DNS diagnostic output / configuration for root causes or errors."
        cli.query(user_query=q, diagnostic_input=piped_input, vendor=args.vendor, show_citations=True)

    elif args.subcommand == "rfc":
        if not args.query_text:
            print("Error: Specify RFC number, e.g. dns-expert rfc 8484")
            sys.exit(1)
        rfc_num = args.query_text[0].replace("rfc", "").strip()
        cli.query(f"Explain RFC {rfc_num} and summarize its key protocol specifications.", source_type="rfc", show_citations=True)

    elif args.subcommand == "stats":
        stats = cli.db.get_stats()
        print(f"Database: {stats['db_path']} ({stats['size_mb']} MB)")
        print(f"Total Chunks: {stats['total_chunks']}")
        print(f"With Vectors: {stats['chunks_with_embeddings']}")
        print(f"By Source: {stats['by_source']}")
        print(f"By Vendor: {stats['by_vendor']}")

    elif args.subcommand == "update":
        cmd_update()


if __name__ == "__main__":
    main()
