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
from itertools import combinations_with_replacement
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


def match_weapon(weapons, name):
    exact = match(weapons, name, ("DisplayName", "Id"))
    if exact is not None:
        return exact

    def canonical(label):
        label = re.sub(r"^(?:the|corsair)\s+", "", label, flags=re.I)
        # Wahapedia omits "Aeldari" on both the single and twin launchers.
        label = re.sub(r"\baeldari (?=missile launcher\b)", "", label, flags=re.I)
        return key(label).removesuffix("s")

    target = canonical(name)
    candidates = [w for w in weapons if any(canonical(label) == target
                  for label in (w["Id"], w.get("DisplayName")) if label)]
    return candidates[0] if len(candidates) == 1 else None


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
        # Allied reprints may omit the damage track shared by the same published
        # sheet (e.g. the four Hell Talons). Require one unambiguous track.
        tracks = defaultdict(set)
        for sheet in self.sheets.values():
            if sheet["damaged_w"] and sheet["damaged_description"]:
                tracks[sheet["source_id"], sheet["name"]].add((sheet["damaged_w"], sheet["damaged_description"]))
        for sheet in self.sheets.values():
            shared = tracks.get((sheet["source_id"], sheet["name"]), set())
            if not sheet["damaged_w"] and not sheet["damaged_description"] and len(shared) == 1:
                sheet["damaged_w"], sheet["damaged_description"] = next(iter(shared))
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
        html_matches = [c for c in candidates if c.get("html_legends") == legends]
        if html_matches:
            return html_matches[0] if len(html_matches) == 1 else None
        candidates = [c for c in candidates if "html_legends" not in c]
        if len(candidates) > 1:
            publication = roster + (" (Warhammer Legends)" if legends else "")
            preferred = [s for s in candidates if self.sources[s["source_id"]]["name"] == publication]
            candidates = preferred or [s for s in candidates if ("Legends" in self.sources[s["source_id"]]["name"]) == legends]
        if len(candidates) == 1:
            publication = self.sources[candidates[0]["source_id"]]["name"]
            if ("Legends" in publication or publication == "Games Workshop: Da Red Gobbo") != legends:
                return None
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
        synced = set()
        buckets = {group["Id"]: group["Weapons"] for group in unit["Weapons"]}
        for row in self.records("wargear", sheet):
            kind = row["type"]
            if kind not in ("Melee", "Ranged"):
                continue
            weapons = buckets.get(kind.upper() + " WEAPONS", [])
            weapon = match_weapon(weapons, row["name"])
            if weapon is None and sheet["name"] == "Soul Grinder" and unit["Id"] != "SOUL GRINDER":
                # Allegiance variants only carry the god-specific weapon selected by that variant.
                continue
            if weapon is None:
                self.notes.add("unmatched weapon", label + " " + row["name"])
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
                    continue
            synced.add((kind, weapon["Id"]))

        # Migrate old importer notes only after their real weapon has been synced.
        # Keep hand-written sections, FAQ supplements and still-unmapped profiles.
        for info in unit["Infos"][:]:
            legacy = re.fullmatch(r"Weapon profile: (.+) \((Ranged|Melee)\)", info["Title"])
            if not legacy:
                continue
            stat_line = r"Range [^,\n]*, A [^,\n]*, (?:BS|WS) [^,\n]*, S [^,\n]*, AP [^,\n]*, D [^,\n]*"
            if not re.fullmatch(stat_line + r"\n[^\n]*", info["Text"]):
                continue
            name, kind = legacy.groups()
            weapon = match_weapon(buckets.get(kind.upper() + " WEAPONS", []), name)
            if weapon is not None and (kind, weapon["Id"]) in synced:
                unit["Infos"].remove(info)

    def sync_abilities(self, unit, sheet, definition):
        records = self.records("abilities", sheet)
        if not records:
            self.notes.add("missing ability list", sheet["link"])
            return
        published, core, army = {}, [], []
        complete = sheet.get("complete_abilities", True)
        for row in records:
            linked = self.rules.get(row["ability_id"], {})
            name = clean(row["name"] or linked.get("name", ""))
            body = clean(row["description"] or linked.get("description", ""))
            if not name or (not body and row["type"] not in {"Core", "Faction"}):
                self.notes.add("incomplete ability record", sheet["link"] + " " + name)
                return
            if row["type"] == "Core":
                add_keywords(core, [(name + " " + row["parameter"]).strip()])
            elif row["type"] == "Faction":
                add_keywords(army, [name])
            else:
                if row.get("model"):
                    body = row["model"] + ": " + body
                title, parts = published.setdefault(key(name), (name, []))
                if body not in parts:
                    parts.append(body)

        if sheet["transport"]:
            published["transport"] = ("Transport", [clean(sheet["transport"])])
        if sheet["damaged_description"] and sheet["damaged_w"]:
            title = "Damaged: " + sheet["damaged_w"] + " Wounds Remaining"
            published[key(title)] = (title, [clean(sheet["damaged_description"])])

        # Preserve abilities used by the client as references, including grants from
        # optional equipment. A uniquely matching body also identifies spelling changes.
        gear = unit["UnitComposition"]["WargearDefinitions"]
        leader_refs = unit.get("LeaderInfo", {}).get("Abilities", [])
        refs = {a for g in gear for a in g.get("GrantsAbilities", [])}
        refs.update(a["AbilityId"] for a in leader_refs)
        member_rules = set()
        for profile in unit["StatLines"]:
            members = self.index.get((sheet["faction_id"], key(profile["StatName"])), [])
            if len(members) == 1 and members[0] != sheet and not self.records("models_cost", members[0]):
                for row in self.records("abilities", members[0]):
                    rule = self.rules.get(row["ability_id"], {})
                    member_rules.add(key((row["name"] or rule.get("name", "")) + " " + row["parameter"]))

        valid_core = []
        old_core = unit["CoreAbilities"]
        for name in core:
            existing = next((s for s in old_core if key(s) == key(name)), None)
            if existing or any(re.fullmatch(a["Regex"], name, re.I) for a in definition["CoreAbilities"]):
                valid_core.append(existing or name)
            else:
                self.notes.add("core ability outside registry", sheet["link"] + " " + name)
                complete = False
        if army:
            section(unit["Infos"], "Faction ability", ", ".join(army))
        elif complete:
            unit["Infos"][:] = [a for a in unit["Infos"] if a["Title"] != "Faction ability"]
        if not complete:
            self.notes.add("partial ability list retained", sheet["link"])
        if complete:
            old_core[:] = [s for s in old_core if s in valid_core or key(s) == "invulnerablesave"
                           or key(s) in member_rules or s in refs]
        add_keywords(old_core, valid_core)

        bodies = defaultdict(list)
        for token, (_, parts) in published.items():
            bodies[key("\n\n".join(parts))].append(token)
        def base_title(title):
            bare = re.sub(r"\s*[\[(](?:once per [^\])]+|aura)[\])]$", "", title, flags=re.I)
            return key(bare).removesuffix("s")
        bases = defaultdict(list)
        for token, (title, _) in published.items():
            bases[base_title(title)].append(token)
        retained, seen = [], set()
        for ability in unit["UnitAbilities"]:
            old = ability["Title"]
            token = key(old)
            text, sep, faq = ability["Text"].partition("\n\nFAQ:")
            equivalent = bodies.get(key(text), [])
            # Only migrate alternate spellings of the same rule. Two distinct
            # abilities can have identical text, especially invulnerable saves.
            if token not in published and len(equivalent) == 1:
                candidate = equivalent[0]
                if re.sub(r"(.)\1+", r"\1", candidate) == re.sub(r"(.)\1+", r"\1", token):
                    token = candidate
            if token not in published and old in refs and len(bases[base_title(old)]) == 1:
                token = bases[base_title(old)][0]
            if token in published:
                title, parts = published[token]
                if key(old) != token:
                    for g in gear:
                        if old in g.get("GrantsAbilities", []):
                            g["GrantsAbilities"] = list(dict.fromkeys(title if a == old else a for a in g["GrantsAbilities"]))
                    for a in leader_refs:
                        if a["AbilityId"] == old:
                            a["AbilityId"] = title
                    ability["Title"] = title
                if token in seen:
                    if sep:
                        prior = next(a for a in retained if key(a["Title"]) == token)
                        if faq not in prior["Text"]:
                            prior["Text"] += sep + faq
                    continue
                prose(ability, "Text", "\n\n".join(parts))
                seen.add(token)
            elif not complete or token in member_rules or old in refs or sep or token.startswith("invulnerablesave") or token in {
                    "leader", "support", "attachedunit", "unitcomposition", "wargearrestrictions", "wargearoptions"}:
                if old in refs and token not in member_rules:
                    self.notes.add("local ability retained by reference", unit["Id"] + ": " + old)
            else:
                continue
            retained.append(ability)
        retained.extend({"Title": title, "Text": "\n\n".join(parts)}
                        for token, (title, parts) in published.items() if token not in seen)
        unit["UnitAbilities"] = retained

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
        # The builder removes the legacy fallback for Aeldari at export time.
        # Other rosters need it even when a unit also has Infantry, Vehicle, etc.
        legacy_categories = {"character", "battleline", "dedicatedtransport", "alliedunits"}
        keywords = {key(w) for w in unit["Keywords"]}
        keywords.update(key(w) for model in models for w in model["Keywords"])
        if legacy_categories.isdisjoint(keywords):
            if "otherdatasheets" not in keywords:
                unit["Keywords"].append("Other Datasheets")
        elif "otherdatasheets" in keywords:
            unit["Keywords"] = [w for w in unit["Keywords"] if key(w) != "otherdatasheets"]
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
        self.sync_abilities(unit, sheet, definition)
        attaches = [self.sheets[x["attached_id"]]["name"] for x in self.leaders.get(sheet["id"], [])
                    if x["attached_id"] in self.sheets]
        # Aeldari faction pack v1.5 adds Warlock Conclave. The December CSV
        # still contains the pre-erratum pair. Retire this guard once corrected.
        if sheet["faction_id"] == "AE" and unit["Id"] == "ELDRAD ULTHRAN" and {key(n) for n in attaches} == {"guardiandefenders", "stormguardians"}:
            attaches.append("Warlock Conclave")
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
        if not sheet["id"].startswith("html:") and options:
            if len(models) == 1 and len(models[0]["Wargear"]) == 1:
                refresh_simple_equipment(unit, sheet, self)
            else:
                for row in options:
                    text = clean(row["description"])
                    if re.search(r"up to .*? of the following|each of this model", text, re.I):
                        self.notes.add("conditional wargear requires manual mapping", label + " " + text.splitlines()[0])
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
        spec = repeated_option(text)
        if spec:
            if len(comp["ModelCompositions"]) == 1 and sync_repeated_slots(unit, comp["ModelCompositions"][0], spec, sheet["loadout"], new_sheet=True):
                continue
            export.notes.add("new sheet requires wargear mapping", sheet["link"])
            return None
        # These phrases describe slot limits, exceptions or dependent choices.
        # Do not turn them into literal item names or a single Max: 1 group.
        if re.search(r"up to .*? of the following|duplicates|each of this model|\*|cannot|unless", text, re.I):
            export.notes.add("new sheet requires wargear mapping", sheet["link"])
            return None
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



def repeated_option(text):
    lines = text.strip().splitlines()
    if not lines:
        return None
    head = lines[0].rstrip(":.")
    extra = re.fullmatch(r"This model can be equipped with up to (two|three|four|[2-4]) of the following(?:, and can take duplicates)?", head, re.I)
    swap = re.fullmatch(r"Each of this model[’']s (.+?) can be replaced with (.+)", head, re.I)
    if not extra and not swap:
        return None
    if swap and len(lines) > 1 and swap[2].lower() != "one of the following":
        return None
    if any(not line.startswith("- ") for line in lines[1:]):
        return None
    alternatives = [line[2:] for line in lines[1:]] or ([swap[2]] if swap else [])
    if not alternatives or any(not re.fullmatch(r"(?:1 )?[\w’' -]+", a) or re.search(r"\band\b", a, re.I) for a in alternatives):
        return None
    count = {"two": 2, "three": 3, "four": 4, "2": 2, "3": 3, "4": 4}
    return (swap[1] if swap else None, None if swap else count[extra[1].lower()],
            [a.removeprefix("1 ") for a in alternatives])


def sync_repeated_slots(unit, model, spec, loadout, *, new_sheet=False):
    """Map an unrestricted per-model choice to independent, selectable slots."""
    if model["Limit"]["Max"] != 1 or len(model["Wargear"]) != 1:
        return False
    gear = model["Wargear"][0]
    definitions = unit["UnitComposition"]["WargearDefinitions"]
    weapons = {w["Id"]: w for group in unit["Weapons"] for w in group["Weapons"]}
    defs = {d["Key"]: d for d in definitions}
    by_name = defaultdict(list)
    for wid, w in weapons.items():
        name = w.get("DisplayName") or wid
        for label in {key(name), key(wid), key(re.split(r"\s+[-–—]\s+", name)[0]),
                      key(re.split(r"\s+[-–—]\s+", wid)[0])}:
            by_name[label].append(wid)

    def resolve(label):
        # Aeldari missile launchers are shortened to "missile launcher" in options.
        for token in (key(label), key(label).removesuffix("s"), key("Aeldari " + label)):
            if token in by_name:
                return by_name[token]
        return []

    def profiles(items):
        return tuple(w for item in items for w in defs.get(item, {}).get("GrantsWeapons", [item]))

    old, count, labels = spec
    choices = [resolve(label) for label in labels]
    if not old and all(key(label) in {"gundrone", "markerdrone", "shielddrone"} for label in labels):
        # Several T'au sheets encode all legal drone pairs as single bundles.
        drone_ids = {"gundrone": "twin pulse carbine", "markerdrone": "marker drone", "shielddrone": "shield drone"}
        ids = [drone_ids[key(label)] for label in labels]
        bundles = [list(bundle) for size in range(1, count + 1) for bundle in combinations_with_replacement(ids, size)]
        legal = {tuple(sorted(bundle)) for bundle in bundles}
        singles = {(item,) for item in ids}
        matches = []
        for group in gear["Options"]:
            if set(group) != {"Max", "Options"} or any(set(c) != {"Items"} for c in group["Options"]):
                continue
            existing = {tuple(sorted(c["Items"])) for c in group["Options"]}
            if group["Max"] == 1 and existing == legal:
                return True
            if group["Max"] == count and existing == singles:
                matches.append(group)
        if len(matches) == 1 and all(item in defs or item in weapons for item in ids):
            matches[0].update(Max=1, Options=[{"Items": bundle} for bundle in bundles])
            return True
    if any(not c for c in choices) or len(set(map(tuple, choices))) != len(choices):
        return False
    replaces = resolve(old) if old else []
    initial = gear["InitialWargear"]
    initial = initial.copy()
    indices = [i for i, item in enumerate(initial) if old and profiles([item]) == tuple(replaces)]
    if old:
        quantities = re.findall(r"\b(\d+)\s+" + re.escape(old) + r"(?=[;,.]|$)", clean(loadout), re.I)
        if len(quantities) != 1 or not indices or len(replaces) != 1:
            return False
        count = int(quantities[0])
        if not 2 <= count <= 4 or len(indices) > count:
            return False
        for _ in range(count - len(indices)):
            indices.append(len(initial))
            initial.append(replaces[0])
        if any(replaces[0] in opt.get("Replaces", []) and len(opt["Replaces"]) != 1 for opt in gear["Options"]):
            return False
    expected = set(map(tuple, choices))
    groups = []
    for opt in gear["Options"]:
        if profiles(opt.get("Replaces", [])) != tuple(replaces):
            continue
        actual = {profiles(c["Items"]) for c in opt["Options"]}
        if not actual & expected:
            continue
        if actual != expected or set(opt) - {"Max", "Replaces", "Options"} or any(set(c) != {"Items"} for c in opt["Options"]):
            return False
        groups.append(opt)
    if len(groups) == count and all(g.get("Max") == 1 for g in groups):
        picks = [tuple(c["Items"]) for g in groups for c in g["Options"]]
        if len(set(picks)) == len(picks) and (not old or len(set(initial[i] for i in indices)) == count):
            return True
    if (not groups and not new_sheet) or len(groups) > 1 or (groups and groups[0].get("Max") not in (1, count)):
        return False

    pending = {}
    def slot_items(items, slot):
        if slot == 1:
            return items.copy()
        base = re.split(r"\s+[-–—]\s+", items[0])[0] if len(items) > 1 else items[0]
        alias = f"{base} {slot}"
        source = defs.get(base, {})
        if set(source) - {"Key", "DisplayName", "Cost", "GrantsWeapons"} or any(i in defs for i in items if i != base):
            raise ValueError
        display = source.get("DisplayName") or re.split(r"\s+[-–—]\s+", weapons[items[0]].get("DisplayName") or base)[0]
        definition = dict(Key=alias, DisplayName=display, Cost=source.get("Cost", 0), GrantsWeapons=items.copy())
        if alias in weapons or (alias in defs and (defs[alias].get("GrantsWeapons") != items or defs[alias].get("Cost", 0) != definition["Cost"]
                or set(defs[alias]) - set(definition))) or (alias in pending and definition != pending[alias]):
            raise ValueError
        if alias not in defs:
            pending[alias] = definition
        return [alias]

    new_groups = []
    new_initial = initial.copy()
    try:
        for slot in range(1, count + 1):
            opt = {"Max": 1}
            if old:
                opt["Replaces"] = slot_items(replaces, slot)
                new_initial[indices[slot-1]] = opt["Replaces"][0]
            opt["Options"] = [{"Items": slot_items(c, slot)} for c in choices]
            new_groups.append(opt)
    except ValueError:
        return False
    position = gear["Options"].index(groups[0]) if groups else len(gear["Options"])
    gear["Options"][position:position + len(groups)] = new_groups
    gear["InitialWargear"] = new_initial
    definitions.extend(pending.values())
    return True


def refresh_simple_equipment(unit, sheet, export):
    # Parse the common single-model replacement form. Preserve detachment options,
    # per-slot aliases, ability references, conditional choices and complex loadouts.
    models = unit["UnitComposition"]["ModelCompositions"]
    if len(models) != 1 or len(models[0]["Wargear"]) != 1:
        return
    gear = models[0]["Wargear"][0]
    for row in export.records("options", sheet):
        description = clean(row["description"])
        spec = repeated_option(description)
        if spec:
            if not sync_repeated_slots(unit, models[0], spec, sheet["loadout"]):
                export.notes.add("repeated wargear requires manual mapping", sheet["link"] + " " + description.splitlines()[0])
        elif re.search(r"up to .*? of the following|each of this model", description, re.I):
            export.notes.add("conditional wargear requires manual mapping", sheet["link"] + " " + description.splitlines()[0])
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
            if not path.exists():
                path = folder/(links[faction].rstrip("/").rsplit("/", 1)[-1] + ".html")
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
                sid = "html:" + faction + ":" + html["Name"] + (":legends" if html["Legends"] else "")
                identity = faction, key(html["Name"])
                if sid in export.sheets:
                    continue
                existing = export.find(faction, {"Id": html["Name"]}, "", html["Legends"])
                if existing:
                    continue
                stub = dict(id=sid, name=html["Name"], faction_id=faction, source_id="", virtual="false",
                            link=links[faction] + "/datasheets.html#" + html["Name"].replace(" ", "-"),
                            transport="", loadout="", damaged_w="", damaged_description="", is_support="",
                            leader_footer="", html_legends=html["Legends"], complete_abilities=html["HasCompleteAbilities"])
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
                for name in html["ArmyAbilities"]:
                    export.by["Datasheets_abilities"][sid].append(dict(name=name, description="", type="Faction", ability_id="", parameter=""))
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
