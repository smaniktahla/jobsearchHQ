# Job Inbox functional validation

- Author: Codex
- Contributors: Codex
- Requested by: Salil
- Created: 2026-12-17
- Last revised by: Codex
- Status: Synthetic regression complete. Genuine formats and independent security review pending.
- Baseline: 1434835 on codex/job-inbox
- Review: [Draft PR #98](https://github.com/smaniktahla/jobsearchHQ/pull/98)

## Evidence and limits

All 32 messages are **synthetic**. No consented, redacted originals were available in the repository or handoff. No mailbox was accessed. Vendor names describe the formats being modeled. Names, listing IDs and examples were invented, and no listing link was visited. These cases were used to develop the fixes. They do not measure production accuracy or satisfy the pilot accuracy gate.

The [fixture library](../tests/fixtures/job_inbox/synthetic/) pairs each .eml file with an entry in [expected.json](../tests/fixtures/job_inbox/synthetic/expected.json). The corpus contains 13 two-job messages, 10 single-job messages and nine messages with no extractable cards. It covers LinkedIn daily alerts, recommendations, shares and repeated listings, Indeed text and HTML, Glassdoor and ZipRecruiter alerts, recruiter and referral text, inline Gmail and Outlook forwards, nested quotes, MIME alternatives, a forwarded attachment, malformed MIME, junk and unsupported links.

## Measured results

| Metric | Baseline | Updated |
| --- | ---: | ---: |
| Exact messages | 22/32 (68.8%) | 32/32 |
| Correct message state | 32/32 | 32/32 |
| Cards returned against 36 expected | 32 | 36 |
| Exact cards among 36 expected | 21/36 (58.3%) | 36/36 |
| Incomplete descriptions incorrectly labeled full | 2 | 0 |
| Expected junk yielding zero jobs | 5/5 | 5/5 |

An exact message has the expected state and ordered list of title, employer, normalized URL, source and description kind. Card counts use per-message multiset intersection so duplicates cannot inflate the result. The comparison excludes location, description wording, confidence and evidence. The same state can conceal missing listings. In particular, the baseline returned empty review messages for the HTML-only content behind a placeholder and for the Glassdoor digest.

The final states were six eligible for automatic import, 19 for review, five junk and two blocked. Two of the reviews intentionally contain no cards. The nine zero-card cases include the two blocked inputs, a nested message/rfc822 attachment and malformed MIME. Inline nested forwards remain supported. The 36 card expectations contain 31 absent descriptions, four snippets and one labeled full JD. One missing employer stays in review.

## Confirmed defects and changes

- **Card boundaries.** HTML introductions could turn into the job title or shift one employer into the next card. Direct board title links now separate cards. An individual LinkedIn share can provide a title and employer on one line.
- **Multipart alternatives.** A text-only instruction to view the email in a browser masked the HTML listings. Alternatives are now selected within each MIME group after all parts are validated.
- **Source and identity.** The parser missed direct Glassdoor and ZipRecruiter paths and stored inconsistent board names. The parser and importer now derive source from recognized hosts. Stable board IDs distinguish changed slugs from genuinely different jobs. Tests include repeat forwarding and duplicates within a digest.
- **Completeness.** Truncated requirements and an empty qualifications heading previously passed the full-description check. Visible truncation, bare mentions and empty sections now fail it. Only labeled, populated descriptions qualify. A conflicting complete flag cannot promote a declared snippet. The import path leaves incomplete raw_jd empty for Paste JD.

## Usage and regression results

PR #91 has daily score, resume and cover letter counters. The inbox uses separate local counters for received messages and imported jobs. In the automatic import and replay test, one delivered job and one replay consumed one message and one import, with no change to any AI counter. Deterministic parsing, review and import made no AI calls. The incomplete descriptions could not be scored. Scheduled processing excludes inbox jobs.

A test configured a one-score allowance, mocked the existing ai_router.chat boundary and explicitly scored the full fixture. A provider error refunded the reservation. Success consumed one score through the fast route, the next request was denied before another provider call, and resume, cover letter and second-user usage stayed unchanged. No paid provider was exercised.

The integrated suite passed 430 tests with six warnings. The Playwright module skipped in the application virtual environment. Both desktop and mobile checks passed separately under system Python with Chromium. All 32 messages also matched the manifest in the rebuilt offline Docker parser. The five-delivery smoke test retained three jobs after inbox deletion.

## Reproduction

Run these commands at the repository root with development dependencies installed. Use a Python environment with Playwright and Chromium for the browser module. The measurement script executes local parser code on the synthetic library only.

```sh
baseline=$(mktemp)
git show 1434835:inbox_parser.py > "$baseline"
python scripts/measure_inbox_fixtures.py "$baseline"
python scripts/measure_inbox_fixtures.py
python -m pytest -q
python -m pytest -q tests/test_job_inbox_ui.py
scripts/test_inbox_sandbox.sh
python scripts/smoke_inbox.py
```

## Outstanding issues

1. Obtain consented, sanitized originals for each provider and forwarding client. Preserve MIME boundaries, layout, encoding, quoting, direct link structure and negative examples. Replace identities and listing identifiers consistently and remove tracking parameters, unique tokens, contact details and routing headers. Keep genuine samples in a separate provenance group. Do not commit originals. Measure a held-out set before claiming template coverage.
2. Opaque redirects, region-specific hosts, changing templates, localized headings, mobile forwards and alternative text that partially describes a digest remain unvalidated. The parser never resolves redirects. Unrecognized formats can require manual review or yield no cards.
3. Description completeness remains heuristic. A silently shortened description can contain both populated headings, and a complete free-form description may lack them. The single synthetic full example cannot establish a real false-positive rate.
4. Real envelope and forwarding identity, provider delivery, sender verification and operational limits remain outside this functional run. Follow the [engineering record](job-inbox.md) for the pending independent review and launch gates. No production deployment or provider setup was performed.

## Offline interoperability and held-out evaluation · 2026-12-22

Author: Codex

The Worker and relay now use the same synthetic recipient format as the app. Deploy both together in staging if needed. The Worker signs the ASCII timestamp, a period, the exact JSON envelope header, a newline and the original MIME bytes. The relay verifies those bytes. Retries use the same format with a fresh timestamp. No old-format fallback is enabled.

Run `sh scripts/test_relay_sandbox.sh` to build the isolated parser image. With Node 22.12+ and the Python dependencies installed, run `JSHQ_TEST_RELAY_DOCKER=1 python -m pytest -q tests/test_inbox_transport.py`. This runs the actual JavaScript handler with mocked fetch and queue bindings, a Docker parser, and in-process relay and app HTTP clients. A repeated synthetic two-job alert should produce one receipt and two candidates. This does not establish real sender identity, provider header provenance, deployed queue behavior, or real-world parsing accuracy.

### Volunteer and sample handling

1. Treat a Help volunteer message as permission to follow up only. Explain the parsing test, who will inspect the redacted sample, the transfer method, retention and deletion before requesting separate, explicit consent. Do not ask testers to forward live mail to the synthetic endpoint, submit attachments in Help, or grant mailbox access.
2. Use only samples the contributor can share. Remove identifiers, addresses, message IDs, contact details, trackers, attachments and unique links locally before transfer. Preserve layout, MIME nesting, encodings, repeated listings and source domains with consistent fictional substitutions. Skip any sample that cannot be safely redacted.
3. Keep the consent record and sample files separate. Use an access-controlled directory outside every checkout. Use opaque filenames such as `case_001.eml`. Independently label expected state and ordered candidates in `expected.json` using the synthetic manifest format. Include multi-job alerts, forwards, negative cases and incomplete descriptions. Freeze labels before running the parser and keep tuning samples separate.
4. Run `python scripts/measure_inbox_fixtures.py --held-out /private/path/to/corpus` with the isolated image. Record only aggregate results and opaque mismatch IDs. The external label identifies the source directory. It does not establish consent, authenticity or successful redaction. The tool cannot verify those.
5. Compare exact cards to expected cards and returned cards separately, plus whole-message matches and classification. Inspect misses for false full descriptions and junk. Delete samples according to the agreed retention window. Keep provider routing off pending independent review and the launch requirements in job-inbox.md.
