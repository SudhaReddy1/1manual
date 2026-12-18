"""Seed Production Technology - Practical Manual Studio (save & resume, batch generation)."""
import hmac
import json
import os
import re
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed_manual_generator as smg  # noqa: E402
from studio_storage import (save_project, load_project, list_projects, projects_dir, set_projects_dir,  # noqa: E402
                            import_projects_from_folder, import_project_bytes, export_project_bytes)

st.set_page_config(page_title="Seed Manual Studio", page_icon="🌱", layout="wide")

# Running on Streamlit Community Cloud? (the server disk there is temporary and shared)
ONLINE = Path(__file__).resolve().as_posix().startswith("/mount/src") or bool(os.getenv("STREAMLIT_SHARING_MODE"))

# Optional password gate: set APP_PASSWORD in the app Secrets to keep strangers out of your app and API key.
_pw = str(smg._secret("APP_PASSWORD", "") or "")
if _pw and not st.session_state.get("ms_authed"):
    st.title("🌱 Seed Manual Studio")
    _entered = st.text_input("Password", type="password")
    if _entered:
        if hmac.compare_digest(_entered.encode(), _pw.encode()):
            st.session_state["ms_authed"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    st.stop()

# All Studio state uses the "ms_" prefix so it never clashes with the Review Article Pipeline page.
DEFAULT_INSTRUCTIONS = """Design this as a facilitator-led, hands-on exercise sheet for a skill enhancement course. The learners are BSc (Agriculture) first-year, second-semester students. Keep aims, materials, and procedure from the source manual. Present as an Exercise (not a Practical Worksheet).

LEVEL AND LANGUAGE
- First-year undergraduate level; simple clear English; plain-language meaning the first time each technical term appears.
- One lab session with basic equipment. Prefer stereomicroscope (do not write "if available").

STRUCTURE (these sections only; do NOT reprint Date, EXERCISE - N, or the title — the exporter adds them)
1. The Seed Production Puzzle — short relatable problem (do not call it a Hook).
2. Session Outcomes
3. Preparation Before Class — concrete actions only; no missing handouts/tables.
4. Principle / Essential Background — essentially ALL substantive content from the source for this topic (intro, definitions in the source's own sentence form, floral parts, pollination types, anthesis, dehiscence, isolation/bagging, etc.). Do not shrink to a short definition list. Drop only true repeats; do not change definition wording style.
5. Materials and Equipment
6. Safety Precautions
7. Procedure — numbered steps; no markdown asterisks (**).
8. Observation Table — real markdown table with header and empty rows.
9. Sketching and Labeling — use [FIGURE SPACE: caption]; include neat labelled diagram tasks from the source.
10. Questions During Activity — include ALL questions already present in the old practical for this topic.
11. Application in Seed Production — "Remember in the field" list.
12. Post-Practical Reflection — 2–3 prompts only, then [WRITING SPACE: 6 lines]

DO NOT INCLUDE
- Interpretation and Result (remove; it clashes with other sections)
- Duplicate title lines such as "Exercise: ..."
- Mistake-check, Mystery Specimen, Teacher notes, Facilitator's Guide
- Long runs of underscore characters (use [WRITING SPACE: ...] markers only)
- "Dissecting microscope (if available)"

FORMAT
- Prefer the source manual's wording for definitions. Common Indian crops. No invented standards; flag gaps as [TEACHER TO VERIFY]."""

S = st.session_state
for key, default in (("ms_sources", []), ("ms_up_n", 0), ("ms_practicals", []), ("ms_old_map", {}), ("ms_old_ranges", ""), ("ms_principles", {}), ("ms_instructions", DEFAULT_INSTRUCTIONS), ("ms_titles_raw", "")):
    if key not in S:
        S[key] = default


def collect_state() -> dict:
    """Everything that gets saved in the project file."""
    practicals = [{"title": p["title"], "content": S.get(f"ms_edit_{p['title']}", p["content"])}
                  for p in S["ms_practicals"]]
    return {"sources": S["ms_sources"], "instructions": S["ms_instructions"],
            "titles_raw": S["ms_titles_raw"], "practicals": practicals,
            "old_map": S["ms_old_map"], "old_ranges": S["ms_old_ranges"],
            "principles": S["ms_principles"]}


def sources_from_saved(data: dict) -> list:
    """Saved projects from the older single-PDF version are converted to a one-item source library."""
    if data.get("sources"):
        return data["sources"]
    if data.get("source_text"):
        return [{"name": data.get("source_name") or "University manual", "kind": "pdf", "url": "",
                 "text": data["source_text"], "pages": data.get("page_count", 0), "primary": True}]
    return []


def autosave():
    save_project(S.get("ms_project_name", "my_manual"), collect_state())


def load_into_session(data: dict, name: str) -> None:
    """Put a saved project's contents into the page state."""
    for k in [k for k in S.keys() if k.startswith(("ms_edit_", "ms_oldnums_", "ms_note_", "ms_principle_"))]:
        del S[k]
    S["ms_sources"] = sources_from_saved(data)
    S.pop("ms_coverage", None)
    S["ms_instructions"] = data.get("instructions", DEFAULT_INSTRUCTIONS)
    S["ms_titles_raw"] = data.get("titles_raw", "")
    S["ms_old_map"] = data.get("old_map", {})
    S["ms_old_ranges"] = data.get("old_ranges", "")
    S["ms_principles"] = data.get("principles", {})
    S["ms_practicals"] = data.get("practicals", [])
    S["ms_project_name"] = name


def apply_table_callback():
    """Runs before the page is redrawn, so it may safely change the practical-list box."""
    rows = smg.parse_mapping_table(S.get("ms_table_paste", ""))
    if not rows:
        S["ms_table_msg"] = ("error", "No rows recognised. Each line needs a number, a title and a source such as "
                                      "'Old 1 + 4' or 'U 1'.")
        return
    S["ms_titles_raw"] = "\n".join(r["title"] for r in rows)
    S["ms_old_map"] = {r["title"]: {"old": ", ".join(map(str, r["old"])), "note": r["note"]} for r in rows}
    for k in [k for k in S.keys() if k.startswith(("ms_oldnums_", "ms_note_", "ms_sel"))]:
        del S[k]
    S.pop("ms_coverage", None)
    autosave()
    S["ms_table_msg"] = ("ok", f"Applied: {len(rows)} practicals, "
                               f"{sum(1 for r in rows if r['old'])} built from old practicals.")


def sorted_practicals(items, titles):
    order = {t: i for i, t in enumerate(titles)}
    return sorted(items, key=lambda p: order.get(p["title"], 10_000))


# ------------------------------------------------------------------ SIDEBAR: Save & Resume
st.sidebar.header("💾 Save & Resume")
project_name = st.sidebar.text_input("Project name", value=S.get("ms_project_name", "my_manual"))
S["ms_project_name"] = project_name
st.sidebar.caption(f"📁 Projects are saved in: `{projects_dir()}`")

if ONLINE:
    st.sidebar.warning("☁️ Online version: files kept on the server are TEMPORARY and can disappear when the app "
                       "restarts or sleeps. At the end of every session, download your project file. "
                       "Next time, restore it below.")
    st.sidebar.download_button("⬇️ Download project file now", export_project_bytes(collect_state()),
                               file_name=f"{project_name}.json", mime="application/json", key="ms_dl_now")
    _restore = st.sidebar.file_uploader("Restore from a saved project file (.json)", type="json", key="ms_restore")
    if _restore is not None and S.get("ms_last_restore") != (_restore.name, _restore.size):
        try:
            _data = json.loads(_restore.getvalue().decode("utf-8"))
            if not isinstance(_data, dict):
                raise ValueError
        except Exception:
            st.sidebar.error("That file is not a valid project file.")
        else:
            S["ms_last_restore"] = (_restore.name, _restore.size)
            load_into_session(_data, Path(_restore.name).stem)
            S["ms_load_notice"] = f"Restored '{Path(_restore.name).stem}' from your file."
            st.rerun()

existing = list_projects()
if existing:
    chosen = st.sidebar.selectbox("Or resume a saved project", ["(none)"] + existing)
    if chosen != "(none)" and st.sidebar.button("📂 Load this project"):
        data = load_project(chosen)
        if data:
            recovered_from = data.pop("_recovered_from_backup", None)
            load_into_session(data, chosen)
            S["ms_load_notice"] = (
                f"The main file for '{chosen}' was unreadable, so it was restored from backup "
                f"'{recovered_from}'. Recent work may be missing." if recovered_from
                else f"Loaded '{chosen}'. You're picked up where you left off.")
            st.rerun()
if S.get("ms_load_notice"):
    st.sidebar.success(S.pop("ms_load_notice"))

if st.sidebar.button("💾 Save progress now"):
    path = save_project(project_name, collect_state())
    st.sidebar.success(f"Saved to {path}")

st.sidebar.caption(
    "Progress also auto-saves after every major step below. Projects live outside the code folder, "
    "so upgrading to a new version of the app never loses them.")

with st.sidebar.expander("🗄️ Project storage, backup & import"):
    st.caption("Every save keeps rolling backups in a `_backups` subfolder, and an unreadable project "
               "file falls back to its newest backup automatically.")
    new_dir = st.text_input("Use a different projects folder", placeholder=r"D:\MyManuals", key="ms_new_dir")
    if st.button("Switch to this folder", key="ms_switch_dir") and new_dir.strip():
        try:
            set_projects_dir(new_dir)
            st.rerun()
        except OSError as e:
            st.error(f"Couldn't use that folder: {e}")

    from_dir = st.text_input("Import projects from another folder", key="ms_import_dir",
                             placeholder=r"C:\Users\DELL\Downloads\SeedManualProjects")
    if st.button("Import from that folder", key="ms_import_btn") and from_dir.strip():
        try:
            copied = import_projects_from_folder(from_dir)
            st.success(f"Imported {len(copied)} project(s)." if copied else
                       "Nothing new to import (already here, or no project files found).")
            if copied:
                st.rerun()
        except FileNotFoundError as e:
            st.error(str(e))

    up = st.file_uploader("Import a project file (.json)", type="json", key="ms_project_upload")
    if up is not None and S.get("ms_last_upload") != (up.name, up.size):
        S["ms_last_upload"] = (up.name, up.size)
        try:
            import_project_bytes(up.name, up.getvalue())
            st.success(f"Imported '{up.name}'. Pick it in the resume list.")
            st.rerun()
        except ValueError as e:
            st.error(str(e))

    if st.button("Prepare a backup download of the open project", key="ms_prep_backup"):
        S["ms_backup_bytes"] = export_project_bytes(collect_state())
    if S.get("ms_backup_bytes"):
        st.download_button("⬇️ Download project file", S["ms_backup_bytes"],
                           file_name=f"{project_name}.json", mime="application/json")

cfg = smg.get_router_settings()
st.sidebar.divider()
st.sidebar.subheader("Gemini connection")
st.sidebar.caption(f"🔌 Model: **{cfg['model']}**")
if len(cfg["model_chain"]) > 1:
    st.sidebar.caption("If it is busy or out of quota, the app switches to: "
                       + ", ".join(cfg["model_chain"][1:]))
if cfg["api_key"]:
    st.sidebar.caption("🔑 API key: loaded")
else:
    st.sidebar.error("API key not found. Online: add GEMINI_API_KEY in the app Settings > Secrets. "
                     "On your computer: paste it into studio_config.py between the quotes, save, and refresh.")

# ------------------------------------------------------------------ MAIN PAGE
st.title("Seed Production Technology – Practical Manual Studio")
st.caption("Your PDF, instructions, practical list and generated worksheets are saved in the project, "
           "so you only upload and type them once. The Review Article Pipeline is not affected.")

# 1. Source library
st.header("1. Source library")
st.caption("Add the university manual, ICAR training manuals and other material. Everything is saved in the "
           "project, so you add each document only once.")
sources = S["ms_sources"]
if sources:
    for i, src in enumerate(list(sources)):
        c1, c2 = st.columns([6, 1])
        kind = "🌐" if src["kind"] == "url" else "📄"
        size = f"{src['pages']} pages, " if src.get("pages") else ""
        tag = "  ⭐ controlling source" if src.get("primary") else ""
        c1.markdown(f"{kind} **{src['name']}** — {size}{len(src['text']):,} characters{tag}")
        if c2.button("Remove", key=f"ms_rmsrc_{i}"):
            sources.pop(i)
            if sources and not any(x.get("primary") for x in sources):
                sources[0]["primary"] = True
            S.pop("ms_coverage", None)
            autosave()
            st.rerun()
    names = [x["name"] for x in sources]
    current = next((x["name"] for x in sources if x.get("primary")), names[0])
    pick = st.selectbox("Controlling source (the university manual; wins if sources disagree)", names,
                        index=names.index(current), key="ms_primary_pick")
    if pick != current:
        for x in sources:
            x["primary"] = x["name"] == pick
        autosave()
        st.rerun()
    with st.expander("Inspect extracted text of a source"):
        look = st.selectbox("Source", names, key="ms_look")
        _full = next(x for x in sources if x["name"] == look)["text"]
        _parts = re.split(r"\n(?=\[PAGE \d+\]\n)", _full)
        st.caption(f"{len(_parts)} pages with text, {len(_full):,} characters in total. "
                   "The whole text is stored and used; this box only shows a slice at a time.")
        _lo, _hi = st.slider("Pages to show (by position in the list)", 1, max(len(_parts), 1),
                             (1, min(10, len(_parts))), key="ms_look_range")
        st.text_area("Text", "\n".join(_parts[_lo - 1:_hi]), height=320, disabled=True,
                     label_visibility="collapsed")
else:
    st.info("No sources yet. Add PDFs or an approved web page below.")

up_files = st.file_uploader("Add PDFs (you can select many at once)", type="pdf", accept_multiple_files=True,
                            key=f"ms_pdfs_{S['ms_up_n']}")
if up_files and st.button("Add to source library", type="primary"):
    added, problems = 0, []
    bar = st.progress(0.0)
    for n, f in enumerate(up_files, 1):
        bar.progress(n / len(up_files))
        if any(x["name"] == f.name for x in sources):
            problems.append(f"{f.name}: already in the library")
            continue
        try:
            with st.spinner(f"Reading {f.name} (picture pages are read one by one, this can take a few minutes)..."):
                text, pages = smg.extract_pdf_text(f.getvalue())
            _rep = smg.last_extract_report
            if _rep.get("read_from_image"):
                problems.append(f"{f.name}: pages read from images: {', '.join(map(str, _rep['read_from_image']))}. "
                                f"Check them. {len(_rep.get('blank', []))} blank pages skipped.")
            if _rep.get("note"):
                problems.append(f"{f.name}: {_rep['note']}")
        except Exception as exc:
            problems.append(f"{f.name}: could not be read ({exc})")
            continue
        if not text:
            problems.append(f"{f.name}: no selectable text (scanned PDF? needs OCR first)")
            continue
        sources.append({"name": f.name, "kind": "pdf", "url": "", "text": text, "pages": pages,
                        "primary": not sources})
        added += 1
    S["ms_up_n"] += 1
    S["ms_add_msg"] = (added, problems)
    S.pop("ms_coverage", None)
    autosave()
    st.rerun()
if S.get("ms_add_msg"):
    added, problems = S.pop("ms_add_msg")
    if added:
        st.success(f"Added {added} source(s) and saved the project.")
    for pr in problems:
        st.warning(pr)

with st.expander("🌐 Add from an approved website (ICAR, ISTA, etc.)"):
    st.caption("Only these domains can be fetched: " + ", ".join(smg._allowed_domains())
               + ". Edit the list in studio_config.py.")
    url = st.text_input("Web page or PDF address", placeholder="https://seedtest.org/...", key="ms_url")
    if st.button("Fetch and add", disabled=not url.strip()):
        try:
            with st.spinner("Downloading..."):
                new = smg.fetch_url_source(url)
            if any(x.get("url") == new["url"] for x in sources):
                st.warning("That address is already in the library.")
            else:
                new["primary"] = not sources
                sources.append(new)
                S.pop("ms_coverage", None)
                autosave()
                st.success(f"Added: {new['name']}")
                st.rerun()
        except ValueError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(f"Could not fetch that address: {exc}")
    st.caption("Website text is a draft source: check it before relying on numbers, and note the address in your records.")

# 1b. Old practicals inside the controlling source
import copy
primary_src = next((x for x in sources if x.get("primary")), sources[0] if sources else None)
old_info = {"method": "none", "sections": {}}
if primary_src:
    old_info = smg.split_old_manual(primary_src["text"], S["ms_old_ranges"], smg.detect_titles(primary_src["text"]))
old_sections = old_info["sections"]
st.subheader("Old practicals found in the controlling source")
if not primary_src:
    st.info("Add the old practical manual in step 1 and mark it as the controlling source.")
else:
    if old_sections:
        st.success(f"Found {len(old_sections)} old practicals (matched by {old_info['method']}). "
                   "Check this list against the book: new practicals can only be built from what is found here.")
        import pandas as pd
        st.dataframe(pd.DataFrame([{"Old No.": n, "Heading found": v["title"],
                                    "Pages": f"{v['start_page']}-{v['end_page']}" if v.get("start_page") else "-",
                                    "Characters": v["chars"], "Found by": v["how"]}
                                   for n, v in old_sections.items()]), hide_index=True)
        pv = st.selectbox("Preview an old practical", list(old_sections), key="ms_old_preview",
                          format_func=lambda n: f"Old {n}: {old_sections[n]['title'][:70]}")
        st.text_area("Text of that old practical", old_sections[pv]["text"], height=300, disabled=True,
                     label_visibility="collapsed")
    else:
        st.warning("Could not find the old practicals automatically. Use the page ranges box below.")
    st.text_area("Fix or add old practicals by page range (optional). One per line, for example  5: 20-24  means "
                 "old practical 5 is on pages 20 to 24.", key="ms_old_ranges", height=100)
    if st.button("💾 Save page ranges"):
        autosave()
        st.rerun()

# 2. Instructions
st.header("2. Instructions for the whole set")
st.caption("Written once and applied to every practical you generate.")
st.text_area("Instructions", key="ms_instructions", height=260, label_visibility="collapsed")
c1, c2 = st.columns([1, 3])
if c1.button("💾 Save instructions"):
    autosave()
    c2.success("Instructions saved.")
if c2.button("Reset to the facilitator-led template"):
    S["ms_instructions"] = DEFAULT_INSTRUCTIONS
    st.rerun()

# 3. Practical list
st.header("3. List of practicals")
st.caption("One practical per line. Paste the practical-record contents, or try auto-detect and then correct it.")


def detect_titles(text: str) -> list[str]:
    found = []
    for line in text.splitlines()[:900]:
        m = re.match(r"^\s*(?:practical\s*)?\d{1,2}\s*[.)\-:]\s*([A-Z][^\n]{12,140}?)\s*(?:\.{2,}\s*)?\d*\s*$",
                     line, flags=re.I)
        if m:
            t = re.sub(r"\s{2,}", " ", m.group(1)).strip(" .")
            if t not in found:
                found.append(t)
    return found


if sources and st.button("🔎 Auto-detect from the controlling source"):
    primary_src = next((x for x in sources if x.get("primary")), sources[0])
    det = detect_titles(primary_src["text"])
    if det:
        S["ms_titles_raw"] = "\n".join(det)
        st.rerun()
    else:
        st.warning("Could not detect titles automatically. Please paste them.")
st.text_area("Practical titles", key="ms_titles_raw", height=180, label_visibility="collapsed")


def clean_title(t: str) -> str:
    """Drop leading numbering copied from the PDF contents, e.g. '2 Study of...' or 'Practical 3: Study of...'."""
    return re.sub(r"^\s*(?:practical\s*)?\d{1,3}\s*[.):\-]?\s+", "", t.strip(), flags=re.I).strip()


titles = []
for _t in S["ms_titles_raw"].splitlines():
    _t = clean_title(_t)
    if _t and _t not in titles:
        titles.append(_t)
if st.button("💾 Save list"):
    autosave()
    st.success(f"Saved {len(titles)} practicals.")

with st.expander("📋 Paste your new-syllabus table with the Old / U mapping"):
    st.caption("Paste the rows as they are (number, title, source), for example:  1  Floral biology of angiosperms...  "
               "Old 1 + 4   or   7  Seed plot selection...  U 1.  'Old' rows are built from those old practicals; "
               "'U' rows are new.")
    table_txt = st.text_area("Table", key="ms_table_paste", height=160, label_visibility="collapsed")
    st.button("Apply table: set the list and the old-practical mapping", key="ms_apply_table",
              on_click=apply_table_callback)
    if S.get("ms_table_msg"):
        kind, msg = S.pop("ms_table_msg")
        (st.error if kind == "error" else st.success)(msg)
    if S["ms_old_map"]:
        st.caption(f"Mapping saved for {len(S['ms_old_map'])} practicals "
                   f"({sum(1 for v in S['ms_old_map'].values() if v['old'])} built from old practicals).")

# 3b. Coverage check
st.header("4. Coverage check")
st.caption("Which practicals does your source library already cover? This is a keyword-based guide: it looks for "
           "each practical's distinctive terms together on the same page. Use it to decide what else to find.")
if not titles or not sources:
    st.info("Add sources (step 1) and the practical list (step 3) first.")
else:
    if st.button("📊 Check coverage"):
        S["ms_coverage"] = smg.analyze_coverage(sources, titles)
    report = S.get("ms_coverage")
    if report and [r["title"] for r in report] != titles:
        report = None                                    # list changed since the check
    if report:
        report = smg.apply_old_map_to_report(copy.deepcopy(report), S["ms_old_map"], old_sections)
    if report:
        n_cov = sum(r["status"] == "covered" for r in report)
        n_par = sum(r["status"] == "partial" for r in report)
        n_not = sum(r["status"] == "not covered" for r in report)
        m1, m2, m3 = st.columns(3)
        m1.metric("✅ Covered", n_cov)
        m2.metric("🟡 Partly covered", n_par)
        m3.metric("❌ Not covered", n_not)
        icon = {"covered": "✅ Covered", "partial": "🟡 Partial", "not covered": "❌ Not covered"}
        import pandas as pd
        st.dataframe(pd.DataFrame([{"No.": i, "Practical": r["title"], "Status": icon[r["status"]],
                                    "Found in": r["where"] or "-",
                                    "Terms not found anywhere": ", ".join(r["missing_terms"])}
                                   for i, r in enumerate(report, 1)]), hide_index=True)
        gaps = smg.gap_list_text(report)
        st.subheader("Still to source")
        st.code(gaps, language=None)
        st.download_button("⬇️ Download this gap list (.txt)", gaps.encode("utf-8"),
                           file_name=f"{project_name}_gaps.txt", key="ms_dl_gaps")
        st.caption("Partly covered means some matching text exists but not all key terms appear together. "
                   "Read the cited pages before relying on it.")

# 4. Generate
st.header("5. Generate worksheets")
done_titles = {p["title"] for p in S["ms_practicals"]}
if not titles:
    st.info("Add at least one practical title in step 3.")
elif not sources:
    st.info("Add at least one source in step 1 first.")
else:
    selected = st.multiselect("Practicals to generate (select several to run them as one batch)", titles,
                              default=[t for t in titles if t not in done_titles][:1], key="ms_sel")
    use_names = st.multiselect("Sources to use", [x["name"] for x in sources],
                               default=[x["name"] for x in sources], key="ms_use_sources")
    skip_done = st.checkbox("Skip practicals that are already generated", value=True, key="ms_skip")
    notes, old_nums, principles = {}, {}, {}
    with st.expander("Per-practical settings: which old practicals to build from, and an optional note", expanded=True):
        st.caption("Principle box: if you paste text, it is placed in section 4 exactly as written. The AI only reports "
                   "SERIOUS discrepancies with your sources, as [TEACHER TO VERIFY] notes after your text; "
                   "it never rewrites it. Leave it empty to have the Principle generated from the sources.")
        st.caption("Type the old practical numbers to use, for example  1, 4  to combine old 1 and old 4 into one. "
                   "Leave it blank for a new practical (the app then picks matching text from your sources).")
        for t in selected:
            c1, c2 = st.columns([1, 2])
            mapped = (S["ms_old_map"].get(t) or {})
            n_in = c1.text_input(f"Old practical no(s): {t}", value=mapped.get("old", ""), key=f"ms_oldnums_{t}")
            n = c2.text_input("Extra note (optional)", key=f"ms_note_{t}",
                              placeholder="e.g. use maize and sunflower examples", value=mapped.get("note", ""))
            nums = smg.parse_old_numbers(n_in)
            if nums:
                old_nums[t] = nums
                lost = [x for x in nums if x not in old_sections]
                if lost:
                    st.warning(f"Old practical(s) {', '.join(map(str, lost))} were not found in the old manual "
                               "(see the list in step 1). Fix them with a page range, or this practical will use keyword matching.")
            if n.strip():
                notes[t] = n
            pt = st.text_area(f"Principle / Essential Background for: {t}  (optional: paste your own text)",
                              value=S["ms_principles"].get(t, ""), key=f"ms_principle_{t}", height=140,
                              placeholder="Paste or type the Principle text here. It goes into the sheet exactly as "
                                          "written; the AI only flags serious discrepancies with your sources.")
            if pt.strip():
                principles[t] = pt
            st.divider()
    if st.button("✨ Generate selected", type="primary", disabled=not (selected and use_names)):
        for t in selected:                                   # remember pasted Principle text in the project
            if principles.get(t):
                S["ms_principles"][t] = principles[t]
            else:
                S["ms_principles"].pop(t, None)
        autosave()
        bar, status = st.progress(0.0), st.empty()

        def on_progress(done, total, title):
            bar.progress(done / total if total else 1.0)
            status.info(f"Working on: {title}" if title else "Finished.")

        def on_result(title, content):
            S["ms_practicals"] = sorted_practicals(
                [p for p in S["ms_practicals"] if p["title"] != title] + [{"title": title, "content": content}],
                titles)
            S.pop(f"ms_edit_{title}", None)
            autosave()                                   # saved the moment each worksheet finishes

        chosen = [x for x in sources if x["name"] in use_names]
        def build(t):
            if old_nums.get(t):
                return smg.build_old_based_excerpt(chosen, t, old_sections, old_nums[t]) \
                    or "(No relevant text was found in the selected sources.)"
            return smg.build_multi_excerpt(chosen, t) or "(No relevant text was found in the selected sources.)"
        directives = {t: smg.old_source_directive([x for x in nums if x in old_sections] or nums)
                      for t, nums in old_nums.items() if any(x in old_sections for x in nums)}
        S["ms_last_result"] = smg.generate_batch(
            selected, "", S["ms_instructions"], per_practical_notes=notes, excerpt_builder=build, directives=directives, principle_texts=principles,
            skip_titles=done_titles if skip_done else (), status_callback=status.warning,
            progress_callback=on_progress, result_callback=on_result)
        st.rerun()

    last = S.pop("ms_last_result", None)
    if last:
        if last["done"]:
            st.success(f"Generated and saved {len(last['done'])} practical(s). "
                       f"Model used: {smg.get_last_used_model() or 'n/a'}. Progress saved.")
        for t, err in last["failed"].items():
            st.error(f"{t}: {err}")
        if last["failed"]:
            st.info("Progress so far is saved. Run again later: finished practicals are skipped.")

# 5. Review / edit / export
st.header("6. Review, edit and export")
if not S["ms_practicals"]:
    st.info("No practicals generated yet.")
else:
    for p in list(S["ms_practicals"]):
        title = p["title"]
        with st.expander(f"📝 {title}"):
            if f"ms_edit_{title}" not in S:
                S[f"ms_edit_{title}"] = p["content"]
            st.text_area("Worksheet (editable)", key=f"ms_edit_{title}", height=420)
            b1, b2, b3 = st.columns(3)
            if b1.button("💾 Save my edits", key=f"ms_save_{title}"):
                S["ms_practicals"] = [{"title": x["title"], "content": S.get(f"ms_edit_{x['title']}", x["content"])}
                                      for x in S["ms_practicals"]]
                autosave()
                st.success("Saved.")
            b2.download_button("⬇️ Download this practical (.docx)",
                               smg.export_manual_docx([(title, S[f"ms_edit_{title}"])]),
                               file_name=f"{re.sub(r'[^A-Za-z0-9]+', '_', title)[:50]}.docx", key=f"ms_dl_{title}")
            if b3.button("🗑️ Remove", key=f"ms_rm_{title}"):
                S["ms_practicals"] = [x for x in S["ms_practicals"] if x["title"] != title]
                S.pop(f"ms_edit_{title}", None)
                autosave()
                st.rerun()
    st.download_button("⬇️ Download the full manual (.docx)",
                       smg.export_manual_docx([(p["title"], S.get(f"ms_edit_{p['title']}", p["content"]))
                                               for p in S["ms_practicals"]]),
                       file_name=f"{project_name}.docx", type="primary", key="ms_dl_all")

st.warning("Generated worksheets are drafts. Verify crop-specific recommendations, calculations, certification "
           "standards, and safety procedures against the approved university syllabus before printing.")
