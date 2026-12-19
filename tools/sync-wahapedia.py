#!/usr/bin/env python3
"""Synchronize WarOrgan WH40K11e rosters from the Wahapedia data export.

Run: python tools/sync-wahapedia.py [--apply] [--source-dir DIR] [--details]
Default is a dry run. --source-dir reads an offline copy of the export.
Source: https://wahapedia.ru/wh40k11ed/the-rules/data-export/
"""
import argparse
import codecs
import concurrent.futures
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "WarOrgan.Data.BuildDataset/Assets/WH40K11e"
URL = "https://wahapedia.ru/wh40k11ed/"
TABLES = """Factions Source Datasheets Abilities Datasheets_models Datasheets_wargear
Datasheets_abilities Datasheets_keywords Datasheets_leader Datasheets_models_cost
Datasheets_unit_composition Datasheets_options Detachments Detachment_abilities
Enhancements Stratagems Detachments_chapter_dp""".split()
CHAPTERS = {"Black Templars", "Blood Angels", "Dark Angels", "Deathwatch",
            "Imperial Fists", "Iron Hands", "Raven Guard", "Salamanders",
            "Space Wolves", "Ultramarines", "White Scars"}
TURN = {"Your turn": "friendly", "Either player’s turn": "any", "Opponent’s turn": "opponent"}


def key(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.replace("Defense", "Defence").replace("defense", "defence")).casefold() if c.isalnum())


def clean(html):
    html = re.sub(r'<(p|div|span)\b[^>]*class="[^"]*\bShowFluff\b[^"]*"[^>]*>.*?</\1>', "", html, flags=re.I | re.S)
    html = re.sub(r'<span class="h_number">[^<]*</span>', "", html)
    html = re.sub(r"<li\b[^>]*>", "\n- ", html, flags=re.I)
    html = re.sub(r"<(?:br\b[^>]*|/(?:p|li|tr|ul|div))>", "\n", html, flags=re.I)
    html = re.sub(r"</t[dh]>", " | ", html, flags=re.I)
    text = unescape(re.sub(r"<[^>]+>", "", html)).replace("\xa0", " ")
    return "\n".join(" ".join(line.split()).removesuffix(" |") for line in text.splitlines() if line.strip().strip("|").strip())


def prose(obj, field, value):
    # The local FAQ is an independent supplement to the rule body.
    existing, sep, faq = (obj.get(field) or "").partition("\n\nFAQ:")
    comparable = lambda s: re.sub(r"\s+", " ", s.translate(str.maketrans("‑–’”", "--'\""))).strip().casefold()
    if value and comparable(existing) != comparable(value):
        obj[field] = value + sep + faq


def group(items, field):
    result = defaultdict(list)
    for item in items:
        result[item[field]].append(item)
    return result


def match(items, name, fields):
    names = {key(name)}
    exact = [o for o in items if any(key(o.get(f) or "") in names for f in fields)]
    if len(exact) == 1:
        return exact[0]
    return None


def parse_table(raw, name):
    # The publisher uses trailing pipes and unquoted, multiline HTML fields.
    lines = raw.decode("utf-8-sig").splitlines()
    fields = lines.pop(0).removesuffix("|").split("|")
    if len(fields) != len(set(fields)) or fields[0] not in {"id", "faction_id", "leader_id", "datasheet_id", "detachment_id", "last_update"}:
        raise ValueError(f"{name}: unexpected header {fields}")
    records, pending = [], []
    for line in lines:
        pending.append(line)
        if not line.endswith("|"):
            continue
        record = "\n".join(pending)
        if record.count("|") < len(fields):
            continue
        parts = record[:-1].split("|")
        if len(parts) != len(fields):
            raise ValueError(f"{name}: malformed record near {record[:45]}")
        records.append(dict(zip(fields, (part.strip() for part in parts))))
        pending.clear()
    if pending or (not records and name != "Detachments_chapter_dp"):
        raise ValueError(f"{name}: incomplete or empty table")
    return records


def read_source(folder):
    def read(table):
        if folder:
            raw = (folder / (table + ".csv")).read_bytes()
        else:
            request = urllib.request.Request(URL + table + ".csv", headers={"User-Agent": "WarOrgan-Dataset/11"})
            for attempt in range(3):
                try:
                    with urllib.request.urlopen(request, timeout=90) as response:
                        raw = response.read()
                    break
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(2 ** attempt)
        return parse_table(raw, table)
    stamp = read("Last_update")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        tables = dict(zip(TABLES, pool.map(read, TABLES)))
    if read("Last_update") != stamp:
        raise ValueError("Export changed during download; run again.")
    print("Wahapedia export:", stamp[0]["last_update"])
    return tables


def section(items, title, value):
    if not value:
        return
    item = match(items, title, ("Title",))
    if item is None:
        items.append({"Title": title, "Text": value})
    else:
        prose(item, "Text", value)


def stat(stats, name, value):
    if not value:
        return
    current = next((s for s in stats if s["Id"] == name), None)
    if current is None:
        stats.append({"Id": name, "Value": value})
    elif current["Value"] != value:
        current["Value"] = value


def update_card(cards, row):
    fields = re.split(r"\b(WHEN|TARGET|EFFECT|RESTRICTIONS)\s*:\s*", clean(row["description"]), flags=re.I)
    parts = {k.upper(): v.strip() for k, v in zip(fields[1::2], fields[2::2])}
    if not parts.get("WHEN") or not parts.get("EFFECT") or not row["cp_cost"].isdigit():
        return False
    card = match(cards, row["name"], ("Name",))
    if card is None:
        card = {"Name": row["name"].title()}
        cards.append(card)
    card.update(Category=row["type"], CPCost=int(row["cp_cost"]))
    if row["turn"] in TURN:
        card["Phase"] = TURN[row["turn"]]
    for field in ("When", "Target", "Effect", "Restrictions"):
        if field.upper() in parts:
            prose(card, field, parts[field.upper()])
        else:
            card.pop(field, None)
    return True


def prices(unit, records, notes):
    tiers, copy_numbers, context = {}, [None], ""
    extras = []
    for row in records:
        label, cost = clean(row["description"]), row["cost"]
        if "dsHeaderAoI" in row["description"]:
            context = label
        if label == "WARGEAR OPTIONS":
            context = label
        if context in {"Assigned Agent", "WARGEAR OPTIONS"}:
            if cost:
                extras.append(f"{context}: {label} — {cost} pts")
                if context == "WARGEAR OPTIONS" and cost.isdigit() and label.lower().startswith("per "):
                    name = key(label[4:])
                    defs = unit["UnitComposition"]["WargearDefinitions"]
                    matches = [d for d in defs if name in {key(d["Key"]), key(d.get("DisplayName") or "")}]
                    for d in matches:
                        d["Cost"] = int(cost)
                    if not matches:
                        weapons = {w["Id"] for group in unit["Weapons"] for w in group["Weapons"]
                                   if name in {key(w["Id"]), key(w.get("DisplayName") or "")}}
                        if len(weapons) == 1:
                            defs.append({"Key": weapons.pop(), "Cost": int(cost)})
            continue
        if label.startswith("YOUR "):
            numbers = [int(x) for x in re.findall(r"(\d+)(?:ST|ND|RD|TH)", label)]
            copy_numbers = list(range(numbers[0], numbers[-1]+1)) if numbers else [None]
        elif cost:
            size = re.fullmatch(r"(\d+) models?", label, re.I)
            if not cost.isdigit() or not size:
                extras.append(f"{label} — {cost} pts")
                continue
            for n in copy_numbers:
                idx = (int(size[1]), n)
                if idx in tiers and tiers[idx] != int(cost):
                    notes.add("conditional points", unit["Id"])
                    return
                tiers[idx] = int(cost)
    if extras:
        section(unit["Infos"], "Additional points costs", "\n".join(extras))
    if tiers:
        result = [dict(**({"UnitCount": n} if n is not None else {}), ModelCount=size, Cost=value)
                  for (size, n), value in tiers.items()]
        if {p.get("UnitCount") is None for p in result} == {False, True}:
            notes.add("conditional points", unit["Id"])
        else:
            models = [m for m in unit["UnitComposition"]["ModelCompositions"] if m.get("UpgradeCost") is None]
            minimum = sum(m.get("Limit", {}).get("Min", 1) for m in models)
            maximum = sum(m.get("Limit", {}).get("Max", 1) for m in models)
            if all(minimum <= p["ModelCount"] <= maximum for p in result):
                unit["Points"] = result
            else:
                notes.add("points incompatible with model composition", unit["Id"])
                section(unit["Infos"], "Published points", "\n".join(f"{p['ModelCount']} models, copy {p.get('UnitCount','any')}: {p['Cost']} pts" for p in result))


class Notes:
    def __init__(self):
        self.items = defaultdict(set)

    def add(self, kind, label):
        self.items[kind].add(label)


class Export:
    def __init__(self, tables):
        self.t = tables
        self.by = {name: group(rows, "datasheet_id") for name, rows in tables.items()
                   if rows and "datasheet_id" in rows[0]}
        self.rules = {a["id"]: a for a in tables["Abilities"]}
        self.sources = {s["id"]: s for s in tables["Source"]}
        self.factions = {key(f["name"]): f["id"] for f in tables["Factions"]}
        self.factions[key("Agents of the Imperium")] = self.factions[key("Imperial Agents")]
        self.sheets = {s["id"]: s for s in tables["Datasheets"] if s["virtual"] == "false"
                       and self.sources.get(s["source_id"], {}).get("edition") in {"11", "0"}
                       and "/wh40k11ed/" in s["link"]}
        self.index = defaultdict(list)
        for sheet in self.sheets.values():
            self.index[sheet["faction_id"], key(sheet["name"])].append(sheet)
        self.leaders = group(tables["Datasheets_leader"], "leader_id")
        self.det = {k: group(tables[k], "detachment_id") for k in
                    ("Stratagems", "Enhancements", "Detachment_abilities", "Detachments_chapter_dp")}
        self.html_count = 0
        self.seen = set()

        self.notes = Notes()

    def faction(self, name):
        return "SM" if name in CHAPTERS else self.factions[key(name)]

    def find(self, faction, unit, roster, legends=False):
        candidates = []
        for name in [unit.get("DisplayName"), unit["Id"]]:
            if name:
                candidates = self.index.get((faction, key(name)), [])
            if candidates:
                break
        if not candidates and faction == "CD" and re.fullmatch(r"(KHORNE|NURGLE|SLAANESH|TZEENTCH) SOUL GRINDER", unit["Id"]):
            candidates = self.index.get((faction, key("Soul Grinder")), [])
        if len(candidates) > 1:
            publication = roster + (" (Warhammer Legends)" if legends else "")
            preferred = [s for s in candidates if self.sources[s["source_id"]]["name"] == publication]
            candidates = preferred or [s for s in candidates if ("Legends" in self.sources[s["source_id"]]["name"]) == legends]
        return candidates[0] if len(candidates) == 1 else None

    def records(self, name, sheet):
        return self.by["Datasheets_" + name].get(sheet["id"], [])

    def sync_profiles(self, unit, sheet, definition):
        self.seen.add(sheet["id"])
        label = sheet["link"]
        models = unit["UnitComposition"]["ModelCompositions"]
        profiles = self.records("models", sheet)
        for row in profiles:
            profile = match(unit["StatLines"], row["name"], ("StatName",))
            if len(profiles) == len(unit["StatLines"]) == 1:
                profile = unit["StatLines"][0]
            if profile is None:
                aliases = re.split(r",\s*|\s+AND\s+|/", row["name"], flags=re.I)
                profiles_for_models = {m["StatlineRef"] for m in models if any(
                    key(m["ModelName"]).rstrip("s") == key(n).rstrip("s") for n in aliases)}
                possible = [s for s in unit["StatLines"] if s["StatName"] in profiles_for_models or
                            any(key(s["StatName"]).rstrip("s") == key(n).rstrip("s") for n in aliases)]
                if len(possible) == 1:
                    profile = possible[0]
            if profile is None:
                self.notes.add("unmatched model profile", label + " " + row["name"])
                section(unit["Infos"], "Model profile: " + row["name"], ", ".join(f"{k} {row[k]}" for k in ("M","T","Sv","W","Ld","OC")))
                continue
            for col in ("M", "T", "Sv", "W", "Ld", "OC"):
                stat(profile["Stats"], "LD" if col == "Ld" else col, row[col])
            if row["inv_sv"].rstrip("*").isdigit():
                inv = next((s["Value"] for s in profile["Stats"] if s["Id"] == "Inv"), "")
                stat(profile["Stats"], "Inv", row["inv_sv"].rstrip("*") + "+" + ("*" if "*" in row["inv_sv"] or "*" in inv or row["inv_sv_descr"] else ""))
            base = re.fullmatch(r"(?:⌀\s*)?([\d.]+(?:\s*[x×]\s*[\d.]+)?)\s*mm", row["base_size"], re.I)
            if base:
                stat(profile["Stats"], "Base", re.sub(r"\s+", "", base[1]).replace("×", "x"))
        for row in self.records("wargear", sheet):
            kind = row["type"]
            if kind not in ("Melee", "Ranged"):
                continue
            bucket = next((s for s in unit["Weapons"] if s["Id"] == kind.upper()+" WEAPONS"), None)
            if not bucket:
                self.notes.add("unmatched weapon", label + " " + row["name"])
                continue
            weapons = bucket["Weapons"]
            weapon = match(weapons, row["name"], ("DisplayName", "Id"))
            if weapon is None:
                names = lambda s: key(re.sub(r"^the\s+", "", s, flags=re.I))
                def weapon_name(value):
                    value = re.sub(r"^(?:the|corsair)\s+", "", value, flags=re.I)
                    return names(value).removesuffix("s")
                aliases = [w for w in weapons if weapon_name(w.get("DisplayName") or w["Id"]) == weapon_name(row["name"])]
                if len(aliases) == 1:
                    weapon = aliases[0]
            if weapon is None and sheet["name"] == "Soul Grinder" and unit["Id"] != "SOUL GRINDER":
                # Allegiance variants only carry the god-specific weapon selected by that variant.
                continue
            if weapon is None:
                self.notes.add("unmatched weapon", label + " " + row["name"])
                section(unit["Infos"], "Weapon profile: " + row["name"] + " (" + kind + ")",
                        f"Range {row['range']}, A {row['A']}, {('WS' if kind == 'Melee' else 'BS')} {row['BS_WS']}, S {row['S']}, AP {row['AP']}, D {row['D']}\n" + clean(row["description"]))
                continue
            values = {"Range": row["range"] + ('"' if row["range"].isdigit() else ""),
                      "WS" if kind == "Melee" else "BS": row["BS_WS"] + ("+" if row["BS_WS"].isdigit() else "")}
            for col in ("A", "S", "AP", "D"):
                values[col] = row[col]
            for name, value in values.items():
                stat(weapon["Stats"], name, value)
            keywords = clean(row["description"]).replace("‑", "-")
            if keywords or weapon.get("Keywords"):
                parts = [k.strip() for k in keywords.split(",") if k.strip()]
                for k in parts:
                    if not any(re.fullmatch(a["Regex"], k, re.I) for a in definition["WeaponAbilities"]):
                        rules = [r for r in self.records("abilities", sheet) if r["type"] == "Wargear profile" and key(r["name"]) == key(k)]
                        if len(rules) == 1 and rules[0]["description"]:
                            definition["WeaponAbilities"].append({"Regex": "^" + re.escape(k) + "$", "Description": clean(rules[0]["description"])})
                if all(any(re.fullmatch(a["Regex"], k, re.I) for a in definition["WeaponAbilities"]) for k in parts):
                    if {key(k) for k in parts} != {key(k) for k in (weapon.get("Keywords") or "").split(",") if k.strip()}:
                        weapon["Keywords"] = ", ".join(parts)
                else:
                    self.notes.add("weapon keyword outside registry", label + " " + keywords)
    def sync_unit(self, unit, sheet, local_ids, definition):
        self.sync_profiles(unit, sheet, definition)
        label = sheet["link"]
        models = unit["UnitComposition"]["ModelCompositions"]
        by_model = defaultdict(list)
        factions = []
        for row in self.records("keywords", sheet):
            word = row["keyword"]
            if row["is_faction_keyword"] == "true":
                factions.append(word)
            else:
                by_model[key(re.sub(r"\s+ONLY$", "", row["model"], flags=re.I))].append(word)
        if factions:
            # Some extra local faction keys register a sheet with an allied roster.
            add_keywords(unit["FactionKeywords"], factions)
        common = by_model.pop("", []) + by_model.pop("allmodels", []) + by_model.pop("all", [])
        add_keywords(unit["Keywords"], common)
        for model in models:
            model["Keywords"] = [w for w in model.get("Keywords", []) if key(w) not in {key(v) for v in unit["Keywords"]}]
            add_keywords(model["Keywords"], [w for w in by_model.get(key(model["ModelName"]), [])
                                             if key(w) not in {key(v) for v in unit["Keywords"]}])
        categories = {key(c["Keyword"]): c["Keyword"] for c in definition["CategoryKeywords"]}
        category_hits = {key(w) for w in unit["Keywords"] + [v for model in models for v in model["Keywords"]]} & categories.keys()
        if not category_hits:
            unit["Keywords"].append("Other Datasheets")
        elif key("Other Datasheets") in category_hits and len(category_hits) > 1:
            unit["Keywords"] = [w for w in unit["Keywords"] if key(w) != key("Other Datasheets")]
        composition = self.records("unit_composition", sheet)
        limits = {}
        for row in composition:
            m = re.fullmatch(r"(\d+)(?:[-–](\d+))?\s+(.+?)(?:\s+models?)?", clean(row["description"]), re.I)
            if m:
                matches = [i for i,model in enumerate(models) if key(model["ModelName"]).rstrip("s") == key(m[3]).rstrip("s")]
                if len(matches) == 1:
                    limits[matches[0]] = {"Min": int(m[1]), "Max": int(m[2] or m[1])}
        published_sizes = [int(size[1]) for row in self.records("models_cost", sheet)
                           if (size := re.fullmatch(r"(\d+) models?", clean(row["description"]), re.I))]
        min_models = sum(lim["Min"] for lim in limits.values())
        max_models = sum(lim["Max"] for lim in limits.values())
        sizes_fit = all(min_models <= size <= max_models for size in published_sizes)
        if sizes_fit and len(limits) == len(models) == len(composition) and all("UpgradeCost" not in m for m in models):
            for i, limit in limits.items():
                models[i]["Limit"] = limit
        elif composition:
            section(unit["Infos"], "Unit composition", "\n".join(clean(r["description"]) for r in composition))
        core, army = [], []
        for row in self.records("abilities", sheet):
            linked = self.rules.get(row["ability_id"], {})
            name = clean(row["name"] or linked.get("name", ""))
            value = clean(row["description"] or linked.get("description", ""))
            if row["type"] == "Core":
                if name:
                    core.append((name + " " + row["parameter"]).strip())
            elif row["type"] == "Faction":
                if name:
                    army.append(name)
            elif name and value:
                section(unit["UnitAbilities"], name, value)
        if core:
            normalized = []
            for name in core:
                old = next((s for s in unit["CoreAbilities"] if key(s)==key(name)), None)
                if old or any(re.fullmatch(a["Regex"], name, re.I) for a in definition["CoreAbilities"]):
                    normalized.append(old or name)
                else:
                    self.notes.add("core ability outside registry", label + " " + name)
            def base_ability(value):
                return re.split(r"\s+(?=[0-9]|D[0-9])", value, maxsplit=1, flags=re.I)[0].casefold()
            incoming = {base_ability(value) for value in normalized}
            unit["CoreAbilities"] = [v for v in unit["CoreAbilities"] if base_ability(v) not in incoming or v in normalized]
            add_keywords(unit["CoreAbilities"], normalized)
        if army:
            section(unit["Infos"], "Faction ability", ", ".join(dict.fromkeys(army)))
        if sheet["transport"]:
            section(unit["UnitAbilities"], "Transport", clean(sheet["transport"]))
        if sheet["damaged_description"] and sheet["damaged_w"]:
            title = next((x["Title"] for x in unit["UnitAbilities"] if x["Title"].lower().startswith("damaged:")), "Damaged: " + sheet["damaged_w"] + " Wounds Remaining")
            section(unit["UnitAbilities"], title,
                    clean(sheet["damaged_description"]))
        attaches = [self.sheets[x["attached_id"]]["name"] for x in self.leaders.get(sheet["id"], [])
                    if x["attached_id"] in self.sheets]
        if attaches:
            links = [local_ids.get(key(name)) for name in attaches]
            if all(links):
                leader = unit.setdefault("LeaderInfo", {})
                if sheet["is_support"] == "true":
                    leader["LeaderType"] = "Support"
                leader["UnitNames"] = list(dict.fromkeys(links))
                if sheet["leader_footer"]:
                    prose(leader, "Description", clean(sheet["leader_footer"]))
            else:
                self.notes.add("leader links outside available rosters", label)
        options = self.records("options", sheet)
        if options and any(clean(o["description"]).casefold() != "none" for o in options):
            section(unit["Infos"], "Wargear options", "\n".join(clean(o["description"]) for o in options))
        if sheet["loadout"]:
            section(unit["Infos"], "Starting equipment", clean(sheet["loadout"]))
        if not sheet["id"].startswith("html:") and len(models) == 1 and options:
            refresh_simple_equipment(unit, sheet, self)
        prices(unit, self.records("models_cost", sheet), self.notes)

    def sync_detachment(self, det, row, faction_name):
        did = row["id"]
        chapter = next((x for x in self.det["Detachments_chapter_dp"].get(did, [])
                        if key(x["keyword"]) == key(faction_name)), None)
        if (chapter or row)["dp"].isdigit():
            det["Cost"] = int((chapter or row)["dp"])
        if row["force_disposition"]:
            det["ForceDispositions"] = [w.strip() for w in row["force_disposition"].split(",")]
        rules = self.det["Detachment_abilities"].get(did, [])
        if rules:
            value = "\n\n".join((r["name"] + "\n" if i else "") + clean(r["description"]) for i,r in enumerate(rules))
            rule = det.setdefault("Rule", {})
            rule["Title"] = rules[0]["name"]
            prose(rule, "Text", value)
        for item in self.det["Stratagems"].get(did, []):
            if not update_card(det["Stratagems"], item):
                self.notes.add("unparsed stratagem", row["name"] + ": " + item["name"])
        for item in self.det["Enhancements"].get(did, []):
            enh = match(det["Enhancements"], item["name"], ("Name",))
            if enh is None:
                enh = {"Name": item["name"]}
                det["Enhancements"].append(enh)
            if item["cost"].isdigit():
                enh["Cost"] = int(item["cost"])
            if item["upgrade"] == "true" and not enh.get("Features"):
                enh["Features"] = "Upgrade"
            prose(enh, "Description", clean(item["description"]))


def add_keywords(target, values):
    known = {key(word) for word in target}
    for word in values:
        if word and key(word) not in known:
            known.add(key(word))
            target.append(word)



def materialize_sheet(export, sheet, roster):
    """Create a sheet only when the export identifies its models, points and default equipment."""
    profiles = export.records("models", sheet)
    if not profiles or not export.records("models_cost", sheet):
        return None
    name = sheet["name"]
    unit = {"Id": name.upper(), "DisplayName": name, "Flags": 0, "UnitAbilities": [], "Infos": [],
            "StatLines": [{"StatName": p["name"], "Stats": [], "Features": "None"} for p in profiles],
            "CoreAbilities": [], "Keywords": [], "FactionKeywords": [], "Weapons": [], "Points": [], "Upgrades": [],
            "UnitComposition": {"ModelCompositions": [], "WargearDefinitions": []}}
    comp = unit["UnitComposition"]
    items = defaultdict(list)
    for kind in ("Ranged", "Melee"):
        weapons = []
        for w in export.records("wargear", sheet):
            if w["type"] != kind:
                continue
            title = clean(w["name"])
            wid = title.lower()
            weapons.append({"Id": wid, "DisplayName": title, "Flags": "None", "Stats": []})
            items[key(title)].append(wid)
            modes = re.split(r" [-–—] ", title, maxsplit=1)
            if len(modes) == 2:
                items[key(modes[0])].append(wid)
        if weapons:
            unit["Weapons"].append({"Id": kind.upper() + " WEAPONS", "DisplayName": kind + " Weapons", "Weapons": weapons})
    def model_key(value):
        return key(" ".join(w.removesuffix("s") for w in value.lower().split()))
    loadouts = {}
    for line in clean(sheet["loadout"]).splitlines():
        m = re.fullmatch(r"(?:(?:The|This|Every|Each)\s+)?(.+?) (?:is|are) equipped with:\s*(.+?)\.?", line, re.I)
        if m:
            loadouts[model_key(m[1])] = m[2]
    if not loadouts:
        return None
    def equipment(text):
        result = []
        if key(text) not in items and " and " in text and all(key(x) in items for x in text.split(" and ")):
            text = text.replace(" and ", "; ")
        for item in re.split(r";\s*|,\s*|\s+and\s+(?=\d+\s)", text.rstrip(".")):
            m = re.fullmatch(r"(?:(\d+)\s+)?(.+)", item.strip())
            if not m:
                continue
            label = m[2]
            ids = items.get(key(label)) or items.get(key(label).removesuffix("s"))
            if not ids:
                wid = label.casefold()
                if not any(d["Key"] == wid for d in comp["WargearDefinitions"]):
                    comp["WargearDefinitions"].append({"Key": wid, "DisplayName": label, "Cost": 0})
                ids = [wid]
            result.extend(list(dict.fromkeys(ids)) * int(m[1] or 1))
        return result
    for entry in export.records("unit_composition", sheet):
        text = clean(entry["description"])
        if "MAXIMUM" in text.upper():
            section(unit["Infos"], "Unit composition", "\n".join(clean(x["description"]) for x in export.records("unit_composition", sheet)))
            continue
        m = re.fullmatch(r"(\d+)(?:[-–](\d+))?\s+([^:\n]+?)(?:\s+[–—]\s+.*)?", text)
        if not m:
            return None
        modelname = re.sub(r"\s+models?$", "", m[3], flags=re.I)
        profile = profiles[0] if len(profiles) == 1 else next((p for p in profiles if
                   key(p["name"]).rstrip("s") == key(modelname).rstrip("s")), None)
        if not profile and " with " in modelname:
            base_model = modelname.split(" with ", 1)[0]
            profile = next((p for p in profiles if model_key(p["name"]) == model_key(base_model)), None)
        gear = loadouts.get(model_key(modelname), loadouts.get("model"))
        if not gear or not profile:
            return None
        model = {"ModelName": modelname, "Limit": {"Min": int(m[1]), "Max": int(m[2] or m[1])},
                 "StatlineRef": profile["name"], "Keywords": [],
                 "Wargear": [{"InitialWargear": equipment(gear), "Options": []}]}
        comp["ModelCompositions"].append(model)
    if not comp["ModelCompositions"]:
        return None
    for row in export.records("options", sheet):
        text = clean(row["description"])
        if text.lower() == "none":
            continue
        head, *choices = text.splitlines()
        head = head.rstrip(".:")
        per = re.match(r"For every (\d+) models in (?:this|the) unit, ", head, re.I)
        if per:
            head = head[per.end():]
        count = re.match(r"(?:up to (\d+)|1|one) ", head, re.I)
        if count:
            head = head[count.end():]
        swap = re.fullmatch(r"(.+?)[’']s (.+?) can be replaced with (.+)", head, re.I)
        swap_each = re.fullmatch(r"(.+?) can each have their (.+?) replaced with (.+)", head, re.I)
        replace_each = re.fullmatch(r"(.+?) can (?:each )?replace their (.+?) with(?::?\s*(.*))", head, re.I)
        add = re.fullmatch(r"(.+?) can (?:each )?be equipped with (.+)", head, re.I)
        parsed = swap or swap_each or replace_each or add
        if not parsed:
            export.notes.add("new sheet requires wargear mapping", sheet["link"])
            return None
        target = re.sub(r"^(?:any number of|the|one|this)\s+", "", parsed[1], flags=re.I)
        target = re.sub(r"\s+models?$", "", target, flags=re.I)
        targets = [m for m in comp["ModelCompositions"] if key(target) in {"model", "models"} or
                   key(m["ModelName"]).rstrip("s") == key(target).rstrip("s")]
        if not targets:
            return None
        alternatives = [c.removeprefix("- ").strip() for c in choices] or [parsed[parsed.lastindex]]
        alternatives = [re.sub(r"\s*\(this model.+?\)$", "", x, flags=re.I) for x in alternatives]
        if not add:
            replaced = equipment(parsed[2])
            targets = [m for m in targets if all(i in m["Wargear"][0]["InitialWargear"] for i in replaced)]
            if not targets:
                return None
        for model in targets:
            gear = model["Wargear"][0]
            opt = {"Max": model["Limit"]["Max"] if head.lower().startswith("any number") else 1}
            if count and count[1]:
                opt["Max"] = int(count[1])
            if per:
                if len(targets) > 1:
                    # WarOrgan applies a group within one ModelComposition.
                    export.notes.add("shared wargear limit across model types", sheet["link"])
                opt["PerXModels"] = int(per[1])
            if not add:
                replaced = equipment(parsed[2])
                if not all(i in gear["InitialWargear"] for i in replaced):
                    return None
                opt["Replaces"] = replaced
            opt["Options"] = [{"Items": equipment(choice)} for choice in alternatives]
            if opt not in gear["Options"]:
                gear["Options"].append(opt)
    choices = {wid for m in comp["ModelCompositions"] for g in m["Wargear"]
               for wid in g["InitialWargear"] + [w for o in g["Options"] for c in o["Options"] for w in c["Items"]]}
    if any(w["Id"] not in choices for ws in unit["Weapons"] for w in ws["Weapons"]):
        export.notes.add("new sheet requires wargear mapping", sheet["link"])
        return None
    return unit



def refresh_simple_equipment(unit, sheet, export):
    # Parse the common single-model replacement form. Preserve detachment options,
    # per-slot aliases, ability references, conditional choices and complex loadouts.
    models = unit["UnitComposition"]["ModelCompositions"]
    if len(models) != 1 or len(models[0]["Wargear"]) != 1:
        return
    gear = models[0]["Wargear"][0]
    if any(set(o) - {"Replaces", "Options", "Max"} for o in gear["Options"]):
        return
    names = defaultdict(set)
    for group in unit["Weapons"]:
        for w in group["Weapons"]:
            for label in (w.get("DisplayName") or w["Id"], w["Id"]):
                names[key(label)].add(w["Id"])
    for w in unit["UnitComposition"]["WargearDefinitions"]:
        names[key(w["Key"])].add(w["Key"])
    def resolve(label):
        label = re.sub(r"^1\s+", "", label.strip(". "))
        ids = names.get(key(label), set())
        return next(iter(ids)) if len(ids) == 1 else None

    for row in export.records("options", sheet):
        text = clean(row["description"])
        m = re.fullmatch(r"This model[’']s ([^\n]+?) can be replaced with (.+)", text, re.S | re.I)
        if not m:
            continue
        old = resolve(m[1])
        if not old or old not in gear["InitialWargear"]:
            continue
        alternatives = m[2].splitlines()
        if len(alternatives) > 1:
            if not re.fullmatch(r"one of the following:?", alternatives.pop(0), re.I):
                continue
        choices = [resolve(x.removeprefix("- ")) for x in alternatives]
        if not choices or not all(choices):
            continue
        previous = [o for o in gear["Options"] if o.get("Replaces") == [old]]
        if len(previous) == 1 and previous[0].get("Max") == 1:
            current = previous[0]["Options"]
            # Preserve paid or aliased alternatives and options from supplementary rules.
            if all(len(o["Items"]) == 1 and o["Items"][0] in choices for o in current):
                existing = {o["Items"][0] for o in current}
                current.extend({"Items": [i]} for i in choices if i not in existing)
        elif not previous and not any(old in o.get("Replaces", []) for o in gear["Options"]):
            gear["Options"].append({"Max": 1, "Replaces": [old], "Options": [{"Items": [i]} for i in choices]})

def include_new_sheets(export, rosters, definition):
    names = {key(p.stem): (p, doc) for p, doc in rosters}
    existing = {(export.faction(doc["Name"]), key(name)) for _,doc in rosters for u in doc["Units"]
                for name in (u["Id"], u.get("DisplayName") or u["Id"])}
    owners = defaultdict(set)
    faction_defs = {f["Name"]: f for f in definition["Factions"]}
    for _, doc in rosters:
        for u in doc["Units"]:
            owners[key(u["Id"])].add(doc["Name"])
    for sheet in export.sheets.values():
        ident = (sheet["faction_id"], key(sheet["name"]))
        if ident in existing:
            continue
        if sheet["source_id"] not in export.sources:
            continue
        publication = export.sources[sheet["source_id"]]["name"]
        base = publication.split(" (")[0]
        if base == "Imperial Agents":
            base = "Agents of the Imperium"
        roster_name = base + (" Legends" if "Legends" in publication else "")
        if publication == "Games Workshop: Da Red Gobbo":
            roster_name = "Orks Legends"
        target = names.get(key(roster_name))
        if not target or export.faction(target[1]["Name"]) != ident[0]:
            continue
        # Some exports include allies, standalone references to embarked crew, or one
        # generic sheet represented by separate playable variants in the dataset.
        allies = {a["FactionKeyword"] for a in faction_defs[target[1]["Name"]].get("Allies", [])}
        if any(faction_defs[name]["FactionKeyword"] in allies for name in owners[ident[1]]):
            continue
        if any(key(u["Id"]).endswith(ident[1]) for u in target[1]["Units"]):
            continue
        if not any(r["cost"].isdigit() and int(r["cost"]) > 0 for r in export.records("models_cost", sheet)):
            continue
        unit = materialize_sheet(export, sheet, target[0].stem)
        if unit:
            target[1]["Units"].append(unit)
            existing.add(ident)
            owners[ident[1]].add(target[1]["Name"])
            export.notes.add("new datasheet", target[0].stem + ": " + sheet["name"])


def supplement_from_pages(export, rosters, folder):
    """Use the project's HTML reader for roster entries missing from the export."""
    import subprocess
    missing = defaultdict(set)
    for path, roster in rosters:
        faction = export.faction(roster["Name"])
        for unit in roster["Units"]:
            if not export.find(faction, unit, roster["Name"], path.stem.endswith(" Legends")):
                missing[faction].add(unit.get("DisplayName") or unit["Id"])
    if not missing:
        return
    project = ROOT/"WarOrgan.Data.WahapediaCheck"
    subprocess.run(["dotnet", "build", str(project), "-c", "Release", "--nologo"], check=True, stdout=sys.stderr)
    binary, = (project/"bin/Release").glob("*/WarOrgan.Data.WahapediaCheck.dll")
    links = {r["id"]: r["link"] for r in export.t["Factions"]}

    def get_page(faction):
        if folder:
            path = folder/(faction + ".html")
            return path.read_bytes() if path.exists() else None
        url = links[faction] + "/datasheets.html"
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=120) as response:
                    return response.read()
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
    def read_cards(page, names):
        if not page:
            return []
        result = subprocess.run(["dotnet", str(binary), "--read-sheets-json", *sorted(names)],
                                input=page, stdout=subprocess.PIPE, check=True)
        return json.loads(result.stdout)

    def individual(job):
        import urllib.error
        import urllib.parse
        faction, name = job
        slug = re.sub(r"[^\w-]+", "-", name.replace("'", "").replace("’", "")).strip("-")
        if folder:
            path = folder/(faction + "@" + slug + ".html")
            page = path.read_bytes() if path.exists() else None
        else:
            url = links[faction] + "/" + urllib.parse.quote(slug)
            page = None
            for attempt in range(3):
                try:
                    with urllib.request.urlopen(url, timeout=60) as response:
                        page = response.read()
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in {404, 410}:
                        break
                    if attempt == 2:
                        raise
                except OSError:
                    if attempt == 2:
                        raise
        return read_cards(page, [name])

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        cards = {}
        for faction, page in zip(missing, pool.map(get_page, missing)):
            if page is None:
                export.notes.add("offline HTML supplement unavailable", faction)
            cards[faction] = read_cards(page, missing[faction])
        jobs = [(f, name) for f, names in missing.items()
                for name in sorted(names - {s["Name"] for s in cards[f]})]
        for (f, _), extra in zip(jobs, pool.map(individual, jobs)):
            cards[f].extend(extra)
        for faction, parsed in cards.items():
            for html in parsed:
                sid = "html:" + faction + ":" + html["Name"]
                identity = faction, key(html["Name"])
                if identity in export.index:
                    continue
                stub = dict(id=sid, name=html["Name"], faction_id=faction, source_id="", virtual="false",
                            link=links[faction] + "/datasheets.html#" + html["Name"].replace(" ", "-"),
                            transport="", loadout="", damaged_w="", damaged_description="", is_support="",
                            leader_footer="")
                export.sheets[sid] = stub
                export.index[identity].append(stub)
                for profile in html["Profiles"]:
                    values = profile["Stats"]
                    if not all(k in values for k in ("M","T","SV","W","LD","OC")):
                        continue
                    export.by["Datasheets_models"][sid].append(dict(M=values["M"], T=values["T"], Sv=values["SV"],
                        W=values["W"], Ld=values["LD"], OC=values["OC"], name=profile["ModelName"] or html["Name"],
                        base_size=(profile["Base"] or "").strip("()"), inv_sv=(html["Invulnerable"] or "").rstrip("+"),
                        inv_sv_descr=""))
                for weapon in html["Weapons"]:
                    v = weapon["Stats"]
                    export.by["Datasheets_wargear"][sid].append(dict(name=weapon["Name"], range=v["Range"].rstrip('"'),
                        type="Melee" if weapon["Melee"] else "Ranged", BS_WS=v.get("BS", v.get("WS","")).rstrip("+"),
                        A=v["A"], S=v["S"], AP=v["AP"], D=v["D"], description=", ".join(weapon["Keywords"])))
                for name, value in html["Abilities"].items():
                    export.by["Datasheets_abilities"][sid].append(dict(name=name, description=value, type="Datasheet", ability_id="", parameter=""))
                for name in html["CoreAbilities"]:
                    export.by["Datasheets_abilities"][sid].append(dict(name=name, description="", type="Core", ability_id="", parameter=""))
                for size in html["Composition"]:
                    export.by["Datasheets_unit_composition"][sid].append(dict(description=f"{size['Min']}-{size['Max']} {size['Name']}"))
                for pts in html["Points"]:
                    first, last = pts["FirstCopy"], pts["LastCopy"]
                    header = "YOUR UNIT COSTS" if (first,last)==(1,None) else f"YOUR {first}TH" + (f" TO {last}TH" if last else "+")
                    export.by["Datasheets_models_cost"][sid].extend([dict(description=header,cost=""),
                        dict(description=f"{pts['Models']} models",cost=str(pts["Cost"]))])
                for word in html["FactionKeywords"]:
                    export.by["Datasheets_keywords"][sid].append(dict(keyword=word,model="",is_faction_keyword="true"))
                export.html_count += 1


def sync_all(export, documents, source_dir=None):
    definition = next(doc for path, doc in documents.items() if path.name == "DataSetDefinition.json")
    patterns = {r"^Deadly Demise(?: (?:2D6|\d+|D\d+(?:\+\d+)?))?$": r"^Deadly Demise(?: (?:\d+|(?:\d+)?D\d+(?:\+\d+)?)(?: \([^)]+\))?)?$",
                r"^Lone Operative$": r'^Lone Operative(?: \d+")?$'}
    for ability in definition["CoreAbilities"]:
        ability["Regex"] = patterns.get(ability["Regex"], ability["Regex"])
    rosters = [(p, d) for p, d in documents.items() if p.parent.name == "Rosters"]
    supplement_from_pages(export, rosters, source_dir)
    include_new_sheets(export, rosters, definition)
    # Chapters also use the parent roster. Resolve leader links to published unit IDs.
    ids = defaultdict(dict)
    for _, roster in rosters:
        for unit in roster["Units"]:
            for name in (unit.get("DisplayName"), unit["Id"]):
                if name:
                    ids[roster["Name"]][key(name)] = unit["Id"]
    checked = Counter()
    used_detachments = set()
    for path, roster in rosters:
        name = roster["Name"]
        faction = export.faction(name)
        links = dict(ids["Space Marines"]) if name in CHAPTERS else {}
        links.update(ids[name])
        referenced = {}
        for unit in roster["Units"]:
            sheet = export.find(faction, unit, name, path.stem.endswith(" Legends"))
            if sheet:
                export.sync_unit(unit, sheet, links, definition)
                for profile in unit["StatLines"]:
                    related = export.index.get((faction, key(profile["StatName"])), [])
                    if len(related) == 1 and related[0]["id"] != sheet["id"] and not export.records("models_cost", related[0]):
                        member = related[0]
                        export.sync_profiles(unit, member, definition)
                        for ability in export.records("abilities", member):
                            if ability["name"] and ability["description"]:
                                section(unit["Infos"], ability["name"], clean(ability["description"]))
                checked["units"] += 1
                if not path.stem.endswith(" Legends"):
                    for ability in export.records("abilities", sheet):
                        if ability["type"] == "Faction":
                            source = export.rules.get(ability["ability_id"])
                            if source and source["name"] and source["description"]:
                                referenced[key(source["name"])] = source
            else:
                export.notes.add("local unit without unique export record", path.stem + ": " + unit["Id"])
        candidates = [d for d in export.t["Detachments"] if d["dp"] and not d["type"] and d["faction_id"] == faction]
        if not path.stem.endswith(" Legends"):
            for row in candidates:
                belongs = faction != "SM" or (row["name"] == "Vow-sworn Crusaders" and name == "Black Templars")
                if belongs and match(roster["Detachments"], row["name"], ("Name",)) is None:
                    roster["Detachments"].append({"Name": row["name"], "Stratagems": [], "Enhancements": [], "Effects": []})
        for det in roster["Detachments"]:
            row = match(candidates, det["Name"], ("name",))
            if row is None:
                export.notes.add("local detachment without export record", path.stem + ": " + det["Name"])
                continue
            export.sync_detachment(det, row, name)
            used_detachments.add(row["id"])
            checked["detachments"] += 1
        for source in referenced.values():
            if match(roster["ArmyRules"], source["name"], ("Title",)) is None:
                section(roster["ArmyRules"], source["name"], clean(source["description"]))
        if roster["ArmyRules"]:
            # An export can include older rules and rules exclusive to another chapter.
            # Match roster headings and include separately exported linked sub-rules.
            rules = [a for a in export.t["Abilities"] if a["faction_id"] == faction]
            for rule in list(roster["ArmyRules"]):
                source = match(rules, rule["Title"], ("name",))
                if not source:
                    source = referenced.get(key(rule["Title"]))
                if not source:
                    equivalents = [a for a in rules if key(a["name"]) == key(rule["Title"])]
                    if equivalents and len({clean(a["description"]) for a in equivalents}) == 1:
                        source = equivalents[0]
                if source:
                    related = [a for a in rules if a is not source and
                               any(key(line) == key(a["name"]) for line in rule["Text"].splitlines())]
                    body = clean(source["description"])
                    for a in related:
                        body += "\n\n" + a["name"] + "\n" + clean(a["description"])
                    prose(rule, "Text", body)
                else:
                    export.notes.add("army rule without unique export record", name + ": " + rule["Title"])
    all_names = {n for roster_ids in ids.values() for n in roster_ids}
    factions_in_dataset = {export.faction(doc["Name"]) for _, doc in rosters}
    for sheet in export.sheets.values():
        if sheet["id"] in export.seen:
            continue
        if sheet["faction_id"] not in factions_in_dataset:
            kind = "export faction outside dataset"
        elif key(sheet["name"]) in all_names:
            kind = "export counterpart represented elsewhere in dataset"
        else:
            kind = "export sheet without local unit ID"
        export.notes.add(kind, sheet["link"])
    for det in export.t["Detachments"]:
        if det["dp"] and not det["type"] and det["id"] not in used_detachments:
            export.notes.add("export detachment without local mapping", det["name"])
    core = [s for s in export.t["Stratagems"] if s["type"] == "Core Stratagem" and not s["detachment_id"]]
    if not core:
        raise ValueError("11th edition core stratagems are missing")
    for row in export.t["Abilities"]:
        if row["faction_id"]:
            continue
        name = row["name"]
        registry = next((a for a in definition["CoreAbilities"] if a["Regex"].casefold().startswith("^" + name.casefold())), None)
        if registry:
            prose(registry, "Description", clean(row["description"]))
    for card in core:
        if not update_card(definition["CoreStratagems"], card):
            export.notes.add("unparsed core stratagem", card["name"])
    checked["rosters"] = len(rosters)
    checked["armies"] = len({r["Name"] for _,r in rosters})
    return checked


def encoded(original, doc):
    data = json.dumps(doc, ensure_ascii=False, indent=2)
    if original.endswith(b"\n"):
        data += "\n"
    if b"\r\n" in original:
        data = data.replace("\n", "\r\n")
    return data.encode("utf-8-sig" if original.startswith(codecs.BOM_UTF8) else "utf-8")


def replace_file(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)



def validate(documents):
    """Run the existing C# validator and exporter on the proposed files in isolation."""
    import shutil
    import subprocess
    project = ROOT/"WarOrgan.Data.BuildDataset"
    subprocess.run(["dotnet", "build", str(project), "-c", "Release", "--nologo"],
                   check=True, stdout=sys.stderr)
    binaries = list((project/"bin/Release").glob("*/WarOrgan.Data.BuildDataset.dll"))
    if len(binaries) != 1:
        raise RuntimeError("Cannot identify Release build output")
    with tempfile.TemporaryDirectory(prefix="warorgan-validation-") as temp:
        stage = Path(temp)
        for file in binaries[0].parent.iterdir():
            if file.is_file():
                shutil.copyfile(file, stage/file.name)
        assets = stage/"Assets/WH40K11e"
        (assets/"Rosters").mkdir(parents=True)
        shutil.copyfile(ASSETS/"README.md", assets/"README.md")
        for path, doc in documents.items():
            (assets/path.relative_to(ASSETS)).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run(["dotnet", str(stage/binaries[0].name)], cwd=stage,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.stdout.decode("utf-8", errors="replace")
        if result.returncode or not re.search(r"Completed with \d+ warnings and 0 errors\.", output) or not list((stage/"Output").glob("*.zip")):
            raise RuntimeError(output)
        print(output.strip().splitlines()[-1])
        archive, = (stage/'Output').glob('*.zip')
        return binaries[0].parent/'Output'/archive.name, archive.read_bytes()

def main():
    os.environ.setdefault("DOTNET_ROLL_FORWARD", "Major")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--details", action="store_true", help="List records requiring manual mapping")
    args = parser.parse_args()
    paths = [ASSETS/"DataSetDefinition.json", *sorted((ASSETS/"Rosters").glob("*.json"))]
    original = {path: path.read_bytes() for path in paths}
    documents = {path: json.loads(data) for path, data in original.items()}
    export = Export(read_source(args.source_dir))
    checked = sync_all(export, documents, args.source_dir)
    print("Additional datasheets from HTML:", export.html_count)
    changes = {p: encoded(original[p], doc) for p, doc in documents.items() if json.loads(original[p]) != doc}
    print("Matched:", dict(checked), "| changed JSON files:", len(changes))
    for kind, labels in sorted(export.notes.items.items()):
        print(f"{kind}: {len(labels)}")
        if args.details:
            for item in sorted(labels):
                print("  " + item)
    if not args.apply or not changes:
        return
    archive, payload = validate(documents)
    written = []
    try:
        for path, content in changes.items():
            if path.read_bytes() != original[path]:
                raise RuntimeError(f"Changed concurrently: {path}")
            replace_file(path, content)
            written.append(path)
        archive.parent.mkdir(exist_ok=True)
        replace_file(archive, payload)
    except BaseException:
        for path in reversed(written):
            if path.read_bytes() == changes[path]:
                replace_file(path, original[path])
        raise
    print(f"Updated {len(written)} files. Dataset: {archive}")


if __name__ == "__main__":
    main()
