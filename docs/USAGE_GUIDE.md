# DNS-Expert: User Manual & Operational Guide

This guide covers all operating modes, slash commands, diagnostic pipe workflows, and practical examples for DNS engineers.

---

## 1. Operating Modes

DNS-Expert supports three primary invocation modes:

```bash
# 1. Interactive REPL Chat
dns-expert

# 2. Direct Single-Shot CLI Query
dns-expert ask "Explain DNS cookies and how they mitigate spoofing attacks"

# 3. Diagnostic Stdin Pipe Mode
dig +dnssec example.com @8.8.8.8 | dns-expert debug "Why is this query returning SERVFAIL?"
```

---

## 2. Interactive REPL Mode

Starting `dns-expert` with no arguments launches the interactive terminal interface:

```text
  ____  _   _ ____    _____                      _   
 |  _ \| \ | / ___|  | ____|_  ___ __   ___ _ __| |_ 
 | | | |  \| \___ \  |  _| \ \/ / '_ \ / _ \ '__| __|
 | |_| | |\  |___) | | |___ >  <| |_) |  __/ |  | |_ 
 |____/|_| \_|____/  |_____/_/\_\ .__/ \___|_|   \__|
                                |_|                  
 [v1.0.0] Local DNS Engineering Assistant (Model: dns-expert)
 Type /help for commands, /quit to exit.

dns-expert> How do I configure QNAME minimisation in Unbound?
```

### Slash Commands in REPL

| Slash Command | Description | Example |
| :--- | :--- | :--- |
| **`/rfc <num>`** | Query specific RFC details and requirements | `/rfc 8484`, `/rfc 1035`, `/rfc 4034` |
| **`/vendor <name>`** | Restrict retrieval knowledge to a specific vendor | `/vendor bind9`, `/vendor unbound`, `/vendor powerdns` |
| **`/vendor all`** | Clear vendor filters and search all sources | `/vendor all` |
| **`/sources`** | Display source documents and citation table for last response | `/sources` |
| **`/stats`** | Show indexed chunk counts, source breakdown, and DB size | `/stats` |
| **`/model <name>`** | Switch active Ollama model | `/model llama3.1:8b`, `/model qwen2.5:7b` |
| **`/clear`** | Reset conversation context and history | `/clear` |
| **`/help`** | Display command reference | `/help` |
| **`/quit`** or **`/exit`** | Exit the application | `/quit` |

---

## 3. Command Line Subcommands

### 1. `dns-expert ask <query>`
Runs a single query and prints the response with rich markdown formatting:
```bash
dns-expert ask "What are the standard TTL recommendations for DNS root and TLD zones?" --citations
```

### 2. `dns-expert debug [optional query]`
Reads input from `stdin` and provides automated root-cause analysis:

```bash
# Debug live dig output
dig +dnssec fail01.dnssec.works @1.1.1.1 | dns-expert debug

# Audit BIND configuration
cat /etc/bind/named.conf.options | dns-expert debug "Audit this configuration for security and recursion risks"

# Validate zone file syntax
cat /var/named/example.com.zone | dns-expert debug "Check for apex CNAME violations or missing glue records"
```

### 3. `dns-expert rfc <number>`
Directly summarizes key sections and technical specifications for any DNS RFC:
```bash
dns-expert rfc 7873
dns-expert rfc 9460
```

### 4. `dns-expert stats`
Prints knowledge base statistics:
```bash
dns-expert stats
```

### 5. `dns-expert update`
Downloads the latest knowledge vault from GitHub Releases and installs it locally.
The knowledge base is rebuilt nightly at 02:00 UTC — run this any time to pull
new RFCs and mailing list discussions indexed since your last update:

```bash
dns-expert update
```

Example output:
```
DNS-Expert Knowledge Base Update
========================================
Source : https://github.com/brettcarr99/dns-expert-model/releases/latest/download/dns_knowledge.dat
Target : ~/.dns-expert/dns_knowledge.db
Current: 48,230 chunks

Downloading latest knowledge vault...
  100% (52 MB / 52 MB)
  Download complete.
Decrypting...

========================================
✓ Update complete.
  Chunks: 48,230 → 53,227  (+4,997)
========================================
```

The knowledge base covers:
- All DNS-relevant RFCs (updated nightly from rfc-editor.org)
- IETF dnsop, dd, and dns-privacy mailing lists (Jan 2023–present, updated nightly via IMAP)
- DNS-OARC operations list (2016–present, updated nightly)
- RIPE NCC dns-wg list (2016–present, updated nightly)
- **IETF meeting minutes, agendas, and slides** for dnsop, deleg, dnssd, add, dprive, and dane — IETF 90 (2014) through IETF 127 (Nov 2026), updated nightly as new meetings are published
- **IETF session YouTube transcripts** — full verbatim transcripts for dnsop, deleg, and dnssd sessions, IETF 121 onwards (earlier meetings being progressively added)

**To stay current automatically**, add a daily cron job:
```bash
# Update at 03:00 each day (after the nightly build completes at ~02:30 UTC)
0 3 * * * /usr/bin/env dns-expert update
```

---

## 4. Practical Workflows & Scenarios

### Scenario A: Configuring Response Policy Zones (RPZ) in BIND 9
```text
dns-expert[bind9]> How do I configure a response policy zone for malware blocking in named.conf?
```
**Output Highlights**:
- Syntactically valid `response-policy { zone "rpz.local"; };` configuration block.
- Zone statement with `type master;` or `type slave;`.
- Explanation of RPZ action triggers (QNAME, IP, Client-IP, NSIP, NSDNAME).
- Grounded in BIND 9 Administrator Reference Manual (ARM).

---

### Scenario B: Diagnosing DNSSEC Validation Breakage
```bash
delv +multiline +vtrace example.com | dns-expert debug
```
**Output Highlights**:
- Parses `delv` trace output step-by-step (Root -> TLD -> Domain).
- Identifies missing DS records, algorithm mismatch, or expired RRSIG signatures.
- References RFC 4035 (Section 5: Resolver Validation Logic).

---

### Scenario C: Designing an Anycast DNS Architecture
```text
dns-expert> What are the BGP Anycast routing best practices for authoritative DNS clusters across multiple data centers?
```
**Output Highlights**:
- Recommendations on BGP AS-PATH prepending and community tagging.
- Handling TCP session persistence and Path MTU Discovery issues (RFC 7766).
- Recommendations from RIPE DNS-WG and DNS-OARC operational mailing lists.

---

### Scenario D: Filtering by Specific Vendor Docs
```text
dns-expert> /vendor coredns
[+] Knowledge retrieval restricted to: COREDNS
dns-expert[coredns]> How do I configure DNS-over-TLS (DoT) upstream forwarding with TLS verification?
```

---

### Scenario E: Querying IETF Meeting Content

Ask about specific meetings or WG sessions — the knowledge base contains minutes, agendas, slides, and (for recent meetings) full session transcripts:

```bash
# What happened at a specific meeting
dns-expert ask "What was discussed at IETF 121 DNSOP?"

# Full summary of all DNS activity at the most recent IETF
dns-expert ask "Give me a full summary of all DNS WG activities at IETF 127"

# What was presented on a specific topic
dns-expert ask "What was presented at the IETF 124 DELEG WG meeting?"

# Track a draft across meetings
dns-expert ask "What drafts were discussed in DNSOP at the last three IETF meetings?"

# Deep-dive from transcripts
dns-expert ask "What did people actually say about DNSSEC key rollover at IETF 126 DNSOP?"
```

**Coverage:** Minutes and agendas for IETF 90–127 (2014–2026). Full YouTube transcripts available for IETF 121, 125, 126, and 127 sessions (dnsop, deleg, dnssd). Earlier transcripts are being progressively added.

When new IETF meetings conclude, the nightly run automatically detects and indexes them — you'll receive a `🆕 NEW IETF MEETING` notification in your nightly email.
