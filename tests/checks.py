"""Loot Advisor regression checks. Each check reads the REAL pipeline outputs (data/scores/*.json,
data/scores/lua/LootData.lua) and/or runs the mod's own Lua (LootAdvisor/Mods/LootAdvisor, read-only through lupa), and
compares them with facts taken from independent sources (game files via tests/gamedata.py, Builds.lua parsed here).
A check that finds nothing to check FAILS (no empty passes).

Every check is a function check_x(env) -> list of failure strings; run.py adds the case counts.
"""
import glob
import html
import json
import os
import re
import shutil
import tempfile

import gamedata

ACTS = (1, 2, 3)


class Env:
    """Where to read from. root = a LootAdvisor folder (the real one, or a scratch copy for --mutate)."""

    def __init__(self, root, mods_lua, builds_lua, lua_patches=None, bp_module=None):
        self.root = root
        self.mods_lua = mods_lua
        self.builds_lua = builds_lua
        self.lua_patches = lua_patches or {}   # file name -> [(old, new)] source replacements (mutations / fixes)
        self.bp_module = bp_module             # build_profiles module to test (default: root/tools)
        self._lua = None
        self.counts = {}

    # ---------------------------------------------------------------- outputs
    def scores(self):
        out = {}
        for p in sorted(glob.glob(os.path.join(self.root, "data", "scores", "*.json"))):
            name = os.path.basename(p)[:-5]
            if name.startswith("_") or name in ("owners", "name_matches"):
                continue
            with open(p, encoding="utf-8") as f:
                out[name] = json.load(f)
        return out

    def items_all(self):
        out = {}
        for p in glob.glob(os.path.join(self.root, "data", "items_all", "*.jsonl")):
            if os.path.basename(p) in ("sources.jsonl", "recipes.jsonl"):
                continue
            with open(p, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        if "stats_id" in r:
                            out[r["stats_id"]] = r
        return out

    def build_profiles(self):
        if self.bp_module is not None:
            return self.bp_module
        import importlib.util
        import sys
        tools = os.path.join(self.root, "tools")
        spec = importlib.util.spec_from_file_location("bp_under_test_" + str(abs(hash(tools))),
                                                      os.path.join(tools, "build_profiles.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, tools)
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(tools)
        self.bp_module = mod
        return mod

    # ---------------------------------------------------------------- the mod's Lua (read-only) + LootData output
    def lua(self):
        if self._lua is None:
            from lupa import LuaRuntime
            L = LuaRuntime(unpack_returned_tuples=True)
            L.execute("""
              Ext = { Utils = { MonotonicTime = function() return 0 end }, IO = {}, Json = {}, Loca = {},
                      Entity = {}, Net = {} }
              setmetatable(Ext.IO, { __index = function() return function() return nil end end })
            """)
            files = [os.path.join(self.mods_lua, "Shared", "Common.lua"),
                     os.path.join(self.root, "data", "scores", "lua", "LootData.lua"),
                     os.path.join(self.mods_lua, "Shared", "ModData.lua"),
                     os.path.join(self.mods_lua, "Shared", "Logic.lua"),
                     os.path.join(self.mods_lua, "Shared", "Api.lua"),
                     os.path.join(self.mods_lua, "Client", "Tooltip.lua")]
            for fp in files:
                with open(fp, encoding="utf-8") as f:
                    src = f.read()
                for old, new in self.lua_patches.get(os.path.basename(fp), []):
                    if old not in src:
                        raise RuntimeError(f"lua patch target not found in {os.path.basename(fp)}: {old[:60]!r}")
                    src = src.replace(old, new)
                L.execute(src)
            self._lua = L
        return self._lua


def lua_list(t):
    if t is None:
        return []
    return [t[i] for i in range(1, len(t) + 1)]


def lua_dict(t):
    return {} if t is None else dict(t.items())


def ctx_for(L, char, b):
    """Selection context whose live classes are exactly the build's classes / subclasses."""
    cl, sc = lua_dict(b.cl), lua_dict(b.sc)
    classes = [{"name": c, "sub": sc.get(c), "level": lv} for c, lv in cl.items()]
    return L.table_from({"name": char, "classes": classes}, recursive=True)


def state_for(L, chars, act, durge, comp_override=None):
    comp = {c: {"team": True, "party": True, "dead": False} for c in chars}
    comp.update(comp_override or {})
    return L.table_from({"act": act, "region": "", "durge": durge, "paths": {}, "comp": comp, "owned": {},
                         "markerPos": {}}, recursive=True)


# ==================================================================== 1. no heavy body armour for raging builds
def check_no_heavy_armour_raging(env):
    gd = gamedata.load()
    if not gd.rage_classes:
        return ["game data: no class with a Rage resource found (Progressions.lsx) - cannot check"]
    fails, n_builds, n_slots = [], 0, 0

    def heavy(sid):
        return sid and gd.armour_group(sid) == "HeavyArmor" and gd.slot(sid) == "Breast"

    # JSON outputs: every raging build, every act, the best/runner/top table and every set's chest (+ alternatives)
    for char, d in env.scores().items():
        for bid, b in d["builds"].items():
            if not set(b["classes"]) & gd.rage_classes:
                continue
            n_builds += 1
            for act, slots in (b.get("best") or {}).items():
                br = slots.get("Breast") or {}
                for sid in [br.get("best"), br.get("runner")] + [t[0] for t in br.get("top") or []]:
                    if sid:
                        n_slots += 1
                        if heavy(sid):
                            fails.append(f"{char}.{bid} act {act} best/runner/top Breast = {sid} (heavy)")
            for act, sts in (b.get("sets") or {}).items():
                for st in sts:
                    it = (st.get("items") or {}).get("Breast")
                    if not it:
                        continue
                    for key in ("sid", "fallback", "owned_alt", "cond_alt"):
                        sid = it.get(key)
                        if isinstance(sid, dict):
                            sid = sid.get("sid")
                        if sid:
                            n_slots += 1
                            if heavy(sid):
                                fails.append(f"{char}.{bid} act {act} set '{st['name']}' Breast {key} = {sid}")
    # LootData.lua (what the mod reads): best pairs, pb, every set's it / fb / pa / oa / ca
    L = env.lua()
    items = L.globals().LA.Data["items"]
    for char, cd in lua_dict(L.globals().LA.Data.chars).items():
        for b in lua_list(cd.b):
            if not set(lua_dict(b.cl)) & gd.rage_classes:
                continue
            n_builds += 1
            for act in ACTS:
                a = b.a[act] if b.a is not None else None
                if a is None:
                    continue
                idxs = []
                pair = a.best["Breast"] if a.best is not None else None
                idxs += lua_list(pair) if pair is not None else []
                if a.pb is not None and a.pb["Breast"]:
                    idxs.append(a.pb["Breast"])
                for st in lua_list(a.sets):
                    for fld in ("it", "fb", "pa", "oa", "ca"):
                        t = st[fld]
                        if t is not None and t["Breast"]:
                            idxs.append(t["Breast"])
                for i in idxs:
                    if not i:
                        continue
                    n_slots += 1
                    sid = items[i].id
                    if heavy(sid):
                        fails.append(f"LootData {char}.{b.id} act {act} Breast = {sid} (heavy)")
    env.counts["raging builds"] = n_builds
    env.counts["raging chest slots"] = n_slots
    if n_builds == 0 or n_slots == 0:
        fails.append(f"nothing checked: {n_builds} raging builds, {n_slots} chest slots")
    return fails


# ==================================================================== 2. every Builds.lua build has a profile
def check_profiles_cover_builds_lua(env):
    fails = []
    builds, origins = gamedata.builds_lua(env.builds_lua)
    ids = [b[0] for b in builds]
    if not ids:
        return ["no builds read from Builds.lua"]
    BP = env.build_profiles()
    missing = [i for i in ids if i not in BP.BUILDS]
    fails += [f"Builds.lua build without a profile: {i}" for i in missing]
    # each origin character the pipeline covers gets every BA.Origins build of its own in the outputs
    scores = env.scores()
    L = env.lua()
    chars = lua_dict(L.globals().LA.Data.chars)
    n_origin = 0
    for char, blist in origins.items():
        if char not in scores:
            continue
        n_origin += 1
        out_json = set(scores[char]["builds"])
        out_lua = {b.id for b in lua_list(chars[char].b)} if char in chars else set()
        for bid in blist:
            if bid not in out_json:
                fails.append(f"{char}: BA.Origins build {bid} missing in data/scores/{char}.json")
            if bid not in out_lua:
                fails.append(f"{char}: BA.Origins build {bid} missing in LootData.lua")
    if n_origin == 0:
        fails.append("no BA.Origins character found in the outputs")
    # the sync must fail loudly on an unknown build: a scratch copy of Builds.lua with one extra build
    src = open(env.builds_lua, encoding="utf-8").read()
    fake = "zz_regression_unknown_build"
    block = ('  {\n    id = "%s", name = "Regression probe", tier = "C",\n    classes = { "Fighter" }, start = "Fighter",\n'
             '    base = { STR = 15, DEX = 14, CON = 15, INT = 8, WIS = 10, CHA = 8 }, plus2 = "STR", plus1 = "CON",\n'
             '    levels = {\n      L("Fighter", { "Fighting Style: Defence" }, { "Defence" }),\n    },\n    gear = "",\n  },\n'
             % fake)
    i = src.index("BA.Builds = {") + len("BA.Builds = {\n")
    tmpd = tempfile.mkdtemp(prefix="la_probe_")
    probe = os.path.join(tmpd, "Builds.lua")
    with open(probe, "w", encoding="utf-8") as f:
        f.write(src[:i] + block + src[i:])
    try:
        BP.sync_with_builds_lua(probe)
        fails.append("sync_with_builds_lua accepted an unknown Builds.lua build (must raise)")
    except Exception as e:  # noqa: BLE001 - any loud failure is fine, it must name the build
        if fake not in str(e):
            fails.append(f"sync_with_builds_lua raised but did not name the unknown build: {e}")
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    env.counts["Builds.lua builds"] = len(ids)
    env.counts["origins checked"] = n_origin
    return fails


# ==================================================================== 3. class proficiencies (Cleric Morningstar/Flail)
def check_class_proficiencies(env):
    gd = gamedata.load()
    builds, _o = gamedata.builds_lua(env.builds_lua)
    start_of = {b[0]: b[1] for b in builds}
    items = env.items_all()
    fails, n_builds, n_items, n_cleric, n_mf = [], 0, 0, 0, 0
    for char, d in env.scores().items():
        for bid, b in d["builds"].items():
            classes = b["classes"]
            start = start_of.get(bid) or next(iter(classes))
            exp = gd.expected_profs(classes, start, b.get("subclasses") or {})
            have = set(b.get("proficiencies") or [])
            n_builds += 1
            lacking = sorted(exp - have)
            if lacking:
                fails.append(f"{char}.{bid}: game grants {lacking} but the build's proficiencies lack them")
            if start == "Cleric":
                n_cleric += 1
            # no item may be marked "no proficiency" / "not proficient" for a proficiency the game grants
            for sid, it in (b.get("items") or {}).items():
                req = set(((items.get(sid) or {}).get("requirements") or {}).get("proficiency") or [])
                if not req:
                    continue
                n_items += 1
                if start == "Cleric" and req & {"Morningstars", "Flails"}:
                    n_mf += 1
                if req & exp and "proficien" in (it.get("why_not") or ""):
                    fails.append(f"{char}.{bid}: {it.get('name') or sid} marked '{it['why_not']}' although the game "
                                 f"grants {sorted(req & exp)}")
    env.counts["builds"] = n_builds
    env.counts["items with a proficiency requirement"] = n_items
    env.counts["Cleric-start builds"] = n_cleric
    env.counts["Morningstar/Flail items on Cleric-start builds"] = n_mf
    if n_builds == 0 or n_items == 0 or n_cleric == 0 or n_mf == 0:
        fails.append(f"nothing (or no Cleric case) checked: builds {n_builds}, items {n_items}, Cleric-start "
                     f"{n_cleric}, Morningstar/Flail items {n_mf}")
    return fails


# ==================================================================== 4. subclass names as the game shows them
def check_subclass_names(env):
    gd = gamedata.load()
    fails, n = [], 0

    def ok(cls, name):
        return name in gd.subclass_names.get(cls, {})
    for char, d in env.scores().items():
        for bid, b in d["builds"].items():
            for cls, name in (b.get("subclasses") or {}).items():
                n += 1
                if not ok(cls, name):
                    fails.append(f"{char}.{bid} json: {cls} subclass {name!r} is not a game name "
                                 f"({sorted(gd.subclass_names.get(cls, {}))})")
    L = env.lua()
    for char, cd in lua_dict(L.globals().LA.Data.chars).items():
        for b in lua_list(cd.b):
            for cls, name in lua_dict(b.sc).items():
                n += 1
                if not ok(cls, name):
                    fails.append(f"LootData {char}.{b.id}: {cls} subclass {name!r} is not a game name")
    env.counts["subclass entries"] = n
    if n == 0:
        fails.append("no subclass entries found")
    return fails


# ==================================================================== 5. list-only items: no frame, no tooltip text
def check_list_only_no_frame_no_text(env):
    L = env.lua()
    G = L.globals()
    chars = lua_dict(G.LA.Data.chars)
    fails, n_runs, n_list, n_rows = [], 0, 0, 0
    for char, cd in chars.items():
        for b in lua_list(cd.b):
            for act in ACTS:
                if b.a is None or b.a[act] is None:
                    continue
                for durge in (False, True):
                    res = G.LA.Logic.Recommend(char, ctx_for(L, char, b), state_for(L, chars, act, durge), b.id, None)
                    if res is None or res.rows is None:
                        continue
                    n_runs += 1
                    G.LA.Tip.Apply(res)
                    advice = G.LA.Tip.advice
                    frames = res.frames
                    by_id = {}
                    for r in lua_list(res.rows):
                        n_rows += 1
                        by_id.setdefault(r.id, []).append(r)
                    for sid, rows in by_id.items():
                        if all(r.mode == "l" and r.s != "owned" for r in rows):
                            n_list += 1
                            if frames[sid]:
                                fails.append(f"{char}.{b.id} act {act}: list-only {sid} gets a frame")
                            if advice[sid] is not None:
                                fails.append(f"{char}.{b.id} act {act}: list-only {sid} gets tooltip text")
    env.counts["Recommend runs"] = n_runs
    env.counts["rows"] = n_rows
    env.counts["list-only items checked"] = n_list
    if n_runs == 0 or n_list == 0:
        fails.append(f"nothing checked: {n_runs} runs, {n_list} list-only items")
    return sorted(set(fails))


# ============================================================ 6. contested owners: chosen among the ACTIVE party only
def check_owner_active_party_only(env):
    """Owner `o` of a unique item is in camp (team, not in the active party): the viewer must NOT see "better on
    <owner>". Positive control: the same owner in the active party -> "better on <owner>" must appear."""
    L = env.lua()
    G = L.globals()
    chars = lua_dict(G.LA.Data.chars)
    items = G.LA.Data["items"]
    # where each item index is recommended: (char, build, act)
    where = {}
    for char, cd in chars.items():
        for b in lua_list(cd.b):
            for act in ACTS:
                a = b.a[act] if b.a is not None else None
                if a is None or a.best is None:
                    continue
                for slot, pair in lua_dict(a.best).items():
                    for i in lua_list(pair):
                        if i:
                            where.setdefault(i, []).append((char, b, act))
    fails, n_cases, n_control = [], 0, 0
    for i in range(1, len(items) + 1):
        it = items[i]
        owners = lua_list(it.o)
        if not owners or lua_list(it.ot) or owners[0] == "darkurge":
            continue
        owner = owners[0]
        viewer = next(((c, b, act) for c, b, act in where.get(i, []) if c not in owners), None)
        if not viewer:
            continue
        c, b, act = viewer
        durge = c == "darkurge"

        def rows_for(comp):
            res = G.LA.Logic.Recommend(c, ctx_for(L, c, b), state_for(L, chars, act, durge, comp), b.id, None)
            return [r for r in lua_list(res.rows) if r.i == i] if res is not None and res.rows is not None else []
        camp = rows_for({owner: {"team": True, "party": False, "dead": False}})
        if not camp:
            continue
        n_cases += 1
        if any(r.s == "better" and r.better == owner for r in camp):
            fails.append(f"{it.id}: {owner} is in camp, yet {c} ({b.id}, act {act}) sees 'better on {owner}'")
        party = rows_for({owner: {"team": True, "party": True, "dead": False}})
        if any(r.s == "better" and r.better == owner for r in party):
            n_control += 1
    env.counts["contested items checked"] = n_cases
    env.counts["positive controls (owner in party -> better on X)"] = n_control
    if n_cases == 0 or n_control == 0:
        fails.append(f"nothing checked: {n_cases} cases, {n_control} positive controls")
    return fails


# ==================================================================== 7-9. Sets page sheet + set validator
def tool_module(env, name):
    """tools/<name>.py of the root under test, imported fresh (a scratch copy may carry a mutation)."""
    cache = env.__dict__.setdefault("_tool_modules", {})
    if name not in cache:
        import importlib.util
        import sys
        tools = os.path.join(env.root, "tools")
        spec = importlib.util.spec_from_file_location(f"{name}_under_test_{abs(hash(tools))}",
                                                      os.path.join(tools, name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, tools)
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(tools)
        cache[name] = mod
    return cache[name]


def sheet_data(env):
    """(build_sets_artifact module, its Data) for the root under test."""
    B = tool_module(env, "build_sets_artifact")
    if "_sheet_D" not in env.__dict__:
        B.BUILDS_LUA = env.builds_lua
        env._sheet_D = B.Data()
    return B, env._sheet_D


def set_sheets(B, D, char, bk, b, BI, level=12):
    """-> [(set label, sheet)] for every set of a build (same inputs as the page generator)."""
    out = []
    for act, sets in (b.get("sets") or {}).items():
        for i, s in enumerate(sets):
            its = {k: v for k, v in (s.get("items") or {}).items() if v and v.get("sid")}
            IB = {v["sid"]: B.item_boosts(D, v["sid"]) for v in its.values()}
            out.append((f"{char}.{bk} act {act} set {i + 1}", B.compute_sheet(D, BI, its, IB, level)))
    return out


def check_sheet_subclass_features(env):
    """Sets page sheet: every build's subclasses carry the game's names, and the subclass features the sheet models
    switch on for them (Hexblade: Hex Warrior attacks with CHA; Draconic Bloodline: Draconic Resilience HP;
    College of Swords / Bladesinging 6: Extra Attack; Eldritch Knight / Arcane Trickster 3: INT spellcasting)."""
    gd = gamedata.load()
    B, D = sheet_data(env)
    fails, n_subs, n_feat = [], 0, 0
    for cls, key in getattr(B, "SHEET_SUB", {}).values():
        if key not in gd.subclass_names.get(cls, {}).values():
            fails.append(f"sheet rule names {cls} subclass {key!r}, not a game subclass of {cls}")
    with open(os.path.join(env.root, "tools", "sets_artifact", "app.js"), encoding="utf-8") as f:
        for m in re.finditer(r'subCls\.(\w+)\s*===\s*"([^"]+)"', f.read()):
            fails.append(f"app.js compares the {m.group(1)} subclass with the literal {m.group(2)!r} "
                         "(use RULES.subs: the game's internal subclass names)")
    for char, d in env.scores().items():
        for bk, b in d["builds"].items():
            BI = B.build_input(D, char, d.get("race"), bk, b)
            internal = {}
            for s_ in BI["subs"]:
                n_subs += 1
                game = gd.subclass_names.get(s_["cls"], {})
                if s_["n"] not in game:
                    fails.append(f"{char}.{bk}: sheet subclass {s_['cls']} {s_['n']!r} is not a game name "
                                 f"({sorted(game)})")
                else:
                    internal[s_["cls"]] = game[s_["n"]]
            lv = dict(b.get("classes") or {})
            want = {"hexblade": internal.get("Warlock") == "Hexblade",
                    "draconic": internal.get("Sorcerer") == "DraconicBloodline",
                    "extra_attack": (internal.get("Bard") == "SwordsCollege" and lv.get("Bard", 0) >= 6) or
                                    (internal.get("Wizard") == "BladesingingSchool" and lv.get("Wizard", 0) >= 6),
                    "int_caster": (internal.get("Fighter") == "EldritchKnight" and lv.get("Fighter", 0) >= 3) or
                                  (internal.get("Rogue") == "ArcaneTrickster" and lv.get("Rogue", 0) >= 3)}
            if not any(want.values()):
                continue
            for label, sh in set_sheets(B, D, char, bk, b, BI):
                n_feat += 1
                if want["draconic"] and not any("Draconic Resilience" in x for x in sh["F"]["hp"]):
                    fails.append(f"{label}: Draconic Bloodline but no Draconic Resilience in the HP ({sh['F']['hp']})")
                if want["extra_attack"] and sh["nAtt"] < 2:
                    fails.append(f"{label}: subclass Extra Attack missing ({sh['nAttF']})")
                if want["int_caster"] and not (sh.get("spell") and "INT" in json.dumps(sh["spell"])):
                    fails.append(f"{label}: INT spellcasting subclass but no INT spell row")
                if want["hexblade"]:
                    M = sh["mods"]
                    for a in sh["attacks"]:
                        rec = D.items.get(a["sid"]) or {}
                        props = (rec.get("weapon") or {}).get("properties") or []
                        own = M["DEX"] if a["ranged"] else max(M["STR"], M["DEX"]) if "Finesse" in props else M["STR"]
                        proficient = any(x.startswith("proficiency") for x in a["hitf"])
                        if proficient and M["CHA"] > own and not a["hitf"][0].startswith("CHA"):
                            fails.append(f"{label}: Hexblade, CHA {M['CHA']:+d} > {own:+d}, yet {a['n']} attacks "
                                         f"with {a['hitf'][0]!r} (Hex Warrior)")
    env.counts["build subclasses"] = n_subs
    env.counts["sets with a modelled subclass feature"] = n_feat
    if n_subs == 0 or n_feat == 0:
        fails.append(f"nothing checked: {n_subs} subclasses, {n_feat} sets with a modelled subclass feature")
    return fails


def _weapon_riders(gd, rec):
    """The weapon's own unconditional damage riders [(amount, type)] from the game stats: WeaponDamage(...) in the
    weapon's boosts and in its root templates' statuses (Balduran's Giantslayer: StrengthModifier Slashing)."""
    st = gd.stats.get(rec["stats_id"]) or {}
    texts = [st.get("DefaultBoosts") or "", st.get("Boosts") or ""]
    for status in ((rec.get("boosts_raw") or {}).get("TemplateStatusList") or "").split(";"):
        texts.append((gd.stats.get(status.strip()) or {}).get("Boosts") or "")
    out = []
    for t in texts:
        for part in t.split(";"):
            m = re.fullmatch(r"\s*WeaponDamage\(\s*([^,()]+?)\s*,\s*(\w+)[^()]*\)\s*", part)
            if m:
                out.append((m.group(1), m.group(2)))
    return out


def check_sheet_weapon_riders(env):
    """Sets page sheet: each weapon's own damage riders count exactly once in its attack row - dice riders and
    stat / number riders (Balduran's Giantslayer adds the Strength modifier). Every weapon with a rider, held alone
    by the first build."""
    gd = gamedata.load()
    B, D = sheet_data(env)
    char, d = next(iter(env.scores().items()))
    bk, b = next(iter(d["builds"].items()))
    BI = B.build_input(D, char, d.get("race"), bk, b)
    abil = {"Strength": "STR", "Dexterity": "DEX", "Constitution": "CON", "Intelligence": "INT", "Wisdom": "WIS",
            "Charisma": "CHA"}
    fails, n_w, n_stat = [], 0, 0
    for sid, rec in sorted(D.items.items()):
        if not rec.get("weapon"):
            continue
        riders = _weapon_riders(gd, rec)
        if not riders:
            continue
        n_w += 1
        slot = "Ranged" if rec.get("slot") == "Ranged Main Weapon" else "MainHand"
        sh = B.compute_sheet(D, BI, {slot: {"sid": sid}}, {sid: B.item_boosts(D, sid)}, 12)
        row = next((a for a in sh["attacks"] if a["slot"] == slot), None)
        if not row:
            fails.append(f"{sid}: no attack row")
            continue
        for amount, typ in riders:
            if re.fullmatch(r"\d+d\d+", amount):
                hits = [x for x in row["dmgf"] if x.startswith(f"{amount} {typ} ")]
                what = f"{amount} {typ}"
            else:
                m = re.fullmatch(r"(\w+?)Modifier", amount)
                n = sh["mods"][abil[m.group(1)]] if m and m.group(1) in abil else \
                    int(amount) if re.fullmatch(r"-?\d+", amount) else None
                if n is None:
                    continue
                n_stat += 1
                if n == 0:
                    continue
                hits = [x for x in row["dmgf"] if x.startswith("%+d %s" % (n, typ))]
                what = "%+d %s (%s)" % (n, typ, amount)
            if len(hits) != 1:
                fails.append(f"{rec.get('name') or sid}: rider {what} counted {len(hits)} times ({row['dmgf']})")
    env.counts["weapons with riders"] = n_w
    env.counts["stat / number riders"] = n_stat
    if n_w == 0 or n_stat == 0:
        fails.append(f"nothing checked: {n_w} weapons with riders, {n_stat} stat / number riders")
    return fails


def _dex_part(cat, cap, dex):
    """The DEX part of body armour AC: none in heavy armour, else the modifier up to the item's cap (None: no cap)."""
    return 0 if cat == "Heavy" else dex if cap is None else min(dex, cap)


def check_sheet_armour_dex_cap(env):
    """Sets page sheet: body armour adds DEX up to the item's own cap, and a cap of None means no cap (Armour of
    Agility is medium armour without one). Every body armour, worn alone by a build with DEX +3 or more."""
    B, D = sheet_data(env)
    probe = None
    for char, d in env.scores().items():
        for bk, b in d["builds"].items():
            BI = B.build_input(D, char, d.get("race"), bk, b)
            if B.compute_sheet(D, BI, {}, {}, 12)["mods"]["DEX"] >= 3:
                probe = BI
                break
        if probe:
            break
    if not probe:
        return ["no build with DEX +3 or more to probe the cap with"]
    fails, n_arm, n_uncapped = [], 0, 0
    for sid, rec in sorted(D.items.items()):
        a = rec.get("armour") or {}
        if rec.get("slot") != "Breast" or a.get("category") not in ("Light", "Medium", "Heavy") or a.get("ac") is None:
            continue
        n_arm += 1
        n_uncapped += a["category"] == "Medium" and a.get("dex_cap") is None
        sh = B.compute_sheet(D, probe, {"Breast": {"sid": sid}}, {sid: B.item_boosts(D, sid)}, 12)
        want = "+ DEX %+d" % _dex_part(a["category"], a.get("dex_cap"), sh["mods"]["DEX"])
        if want not in sh["F"]["ac"][0]:
            fails.append(f"{rec.get('name') or sid} ({a['category']}, cap {a.get('dex_cap')}): want {want!r}, "
                         f"sheet says {sh['F']['ac'][0]!r}")
    env.counts["body armours"] = n_arm
    env.counts["medium armours without a cap"] = n_uncapped
    if n_arm == 0 or n_uncapped == 0:
        fails.append(f"nothing checked: {n_arm} body armours, {n_uncapped} medium armours without a cap")
    return fails


def check_page_armour_dex_cap(env):
    """Sets page (app.js): the live sheet and the item card read a missing DEX cap as no cap, never as a number."""
    app = getattr(env, "file_overrides", {}).get("app.js") or _read(REPO, "tools", "sets_artifact", "app.js")
    fails = [f"app.js turns a missing DEX cap into a number: {m.group(0)!r}"
             for m in re.finditer(r"cap\s*!=\s*null\s*\?\s*[\w.]*cap\s*:\s*\d", app)]
    if "cap != null ? Math.min(M.DEX, cap) : M.DEX" not in app:
        fails.append("app.js: the sheet's DEX part is not 'cap != null ? Math.min(M.DEX, cap) : M.DEX'")
    return fails

def check_ranged_offhand_hand_crossbow(env):
    """Only hand crossbows can be dual-wielded as ranged weapons: the set validator (score_items.slot_ok) refuses any
    other ranged weapon in the ranged off hand, and every current set's ranged off hand (and its main) is one.
    Hand crossbow = the game's weapon Proficiency Group HandCrossbows."""
    gd = gamedata.load()
    S = tool_module(env, "score_items")
    items = env.items_all()

    def handxbow(sid):
        return "HandCrossbows" in str((gd.stats.get(sid) or {}).get("Proficiency Group") or "")
    ranged = sorted(sid for sid, r in items.items() if r.get("slot") == "Ranged Main Weapon" and r.get("weapon"))
    hx = [s for s in ranged if handxbow(s)]
    other = [s for s in ranged if not handxbow(s)]
    fails, n_val, n_sets = [], 0, 0
    if hx:
        for sid in hx + other:
            for chosen in ({}, {"Ranged": {"sid": hx[0]}}):
                n_val += 1
                ok = S.slot_ok(sid, "RangedOff", dict(chosen), items)
                if ok != handxbow(sid):
                    fails.append(f"validator: {items[sid].get('name') or sid} in the ranged off hand "
                                 f"{'allowed' if ok else 'refused'} (next to {chosen or 'nothing'})")
    for char, d in env.scores().items():
        for bk, b in d["builds"].items():
            for act, sets in (b.get("sets") or {}).items():
                for i, s in enumerate(sets):
                    its = s.get("items") or {}
                    if not (its.get("RangedOff") or {}).get("sid"):
                        continue
                    n_sets += 1
                    for slot in ("RangedOff", "Ranged"):
                        sid = (its.get(slot) or {}).get("sid")
                        if sid and not handxbow(sid):
                            fails.append(f"{char}.{bk} act {act} set {i + 1}: {slot} {sid} is not a hand crossbow "
                                         "but the ranged off hand is used")
    env.counts["validator cases"] = n_val
    env.counts["sets with a ranged off hand"] = n_sets
    if not hx or not other or n_val == 0:
        fails.append(f"nothing checked: {len(hx)} hand crossbows, {len(other)} other ranged weapons")
    return fails



# ==================================================================== 10. first builds follow Build Advisor; ruled owners
# Destructive Wrath maximises every Chain Lightning target and Markoheshkir's item spells, so Gale's kit.
RULED_OWNERS = {"MAG_TheChromatic_Staff": "gale", "MAG_EndGameCaster_Hood": "gale", "MAG_EndGameCaster_Cloak": "gale"}


def check_first_builds_and_ruled_owners(env):
    """Each origin's first build in LootData is Build Advisor's first build for that origin (when Loot Advisor
    profiles it), and every item in RULED_OWNERS has exactly that owner."""
    G = env.lua().globals()
    chars = lua_dict(G.LA.Data.chars)
    _builds, origins = gamedata.builds_lua(env.builds_lua)
    fails, n_first = [], 0
    for char, cd in chars.items():
        ids = [b.id for b in lua_list(cd.b)]
        want = next((b for b in origins.get(char, []) if b in ids), None)
        if want is None:
            continue
        n_first += 1
        if ids[0] != want:
            fails.append(f"{char}: first build {ids[0]}, Build Advisor's first is {want}")
    items = G.LA.Data["items"]
    owners = {items[i].id: lua_list(items[i].o) for i in range(1, len(items) + 1)}
    for sid, who in RULED_OWNERS.items():
        if owners.get(sid) != [who]:
            fails.append(f"{sid}: owners {owners.get(sid)}, ruled {who}")
    env.counts["origins with a Build Advisor first build"] = n_first
    env.counts["ruled owners"] = len(RULED_OWNERS)
    if n_first == 0:
        fails.append("nothing checked: no origin has a Build Advisor build")
    return fails

# ==================================================================== 11. Noesis only from Ext.UI.Defer
# Noesis renders in parallel with Lua. Before Script Extender v33 (no Ext.UI.Defer) a walk of the UI tree from the
# game tick can reach an element the UI has just freed and crash the game, so the client must not touch the tree
# there unless the player opts in; with Ext.UI.Defer every touch must happen inside the deferred callback.
CLIENT_STUB = r"""
STUB = { touches = 0, outside = 0, cells = 0, inDefer = false, prints = {}, queue = {}, handlers = {},
         winTicks = 0, t = 0, settings = nil }
local function touch(cell)
  STUB.touches = STUB.touches + 1
  if not STUB.inDefer then STUB.outside = STUB.outside + 1 end
  if cell then STUB.cells = STUB.cells + 1 end
end
local function node(ty, name, kids, cell, props)
  local d = { Type = ty, Name = name, kids = kids or {}, props = props or {} }
  return setmetatable({}, { __index = function(_, k)
    touch(cell)
    if k == "Type" then return d.Type end
    if k == "Name" then return d.Name end
    if k == "VisualChildrenCount" then return #d.kids end
    if k == "VisualChild" then return function(_, i) touch(cell); return d.kids[i] end end
    if k == "Find" then return function(_, n) touch(cell); return n == "ContentRoot" and STUB.content or nil end end
    if k == "GetProperty" then return function(_, p) touch(cell); return d.props[p] end end
    if k == "SetProperty" or k == "Resource" then return function() touch(cell) end end
    return nil
  end })
end
local function itemCell()
  return node("Grid", "Cell", { node("Image", "Back", nil, true), node("Rectangle", "Icon", nil, true),
                                node("Image", "Front", nil, true) }, true)
end
local deep = itemCell()
for _ = 1, 40 do deep = node("Border", "Wrap", { deep }) end
STUB.contentKids = {
  node("ls.UIWidget", "ContainerInventory", { node("Grid", "Slots", { itemCell(), itemCell(), deep }) }),
  node("ls.UIWidget", "Minimap", { node("Canvas", "Markers", {}) }) }
STUB.content = node("Grid", "ContentRoot", STUB.contentKids)
STUB.mk = node
STUB.root = node("Grid", "Root", { STUB.content })
local function out(s) STUB.prints[#STUB.prints + 1] = tostring(s) end
Ext = { Utils = { MonotonicTime = function() STUB.t = STUB.t + 250; return STUB.t end, Print = out,
                  PrintError = out, PrintWarning = out },
        IO = { LoadFile = function() return STUB.settings and "{}" or nil end, SaveFile = function() end },
        Json = { Parse = function() return STUB.settings end, Stringify = function() return "{}" end },
        UI = { GetRoot = function() touch(); return STUB.root end },
        Entity = { Get = function() return nil end }, Template = {}, Net = {}, Loca = {}, Events = {},
        RegisterConsoleCommand = function() end }
for _, ev in ipairs({ "Tick", "KeyInput", "NetMessage", "SessionLoaded", "ResetCompleted" }) do
  Ext.Events[ev] = { Subscribe = function(_, f) STUB.handlers[ev] = f end }
end
"""


def client_lua(env, defer, settings=None):
    """A fresh Lua state with the mod's client loop (Common, UiTree, Paint, Tooltip, Main) on a stub Ext whose UI tree
    counts every access. env.lua_patches apply by file name."""
    from lupa import LuaRuntime
    L = LuaRuntime(unpack_returned_tuples=True)
    L.execute(CLIENT_STUB)
    G = L.globals()
    if defer:
        L.execute("Ext.UI.Defer = function(f) STUB.queue[#STUB.queue + 1] = f end")
    if settings:
        G.STUB.settings = L.table_from(settings)
    for rel in ("Shared/Common.lua", "Client/UiTree.lua", "Client/Paint.lua", "Client/Tooltip.lua", "Client/Main.lua"):
        with open(os.path.join(env.mods_lua, *rel.split("/")), encoding="utf-8") as f:
            src = f.read()
        for old, new in env.lua_patches.get(os.path.basename(rel), []):
            if old not in src:
                raise RuntimeError(f"lua patch target not found in {rel}: {old[:60]!r}")
            src = src.replace(old, new)
        if rel == "Shared/Common.lua":
            L.execute(src)
            L.execute("LA.Win = { Init = function() end, Toggle = function() end,"
                      " Tick = function() STUB.winTicks = STUB.winTicks + 1 end }")
        else:
            L.execute(src)
    return L


def run_ticks(L, n, session=True):
    """SessionLoaded (unless session=False), then n game ticks; queued Defer callbacks run between ticks, as the UI
    update would."""
    L.execute("""
      local n = ...
      if SESSION then STUB.handlers.SessionLoaded() end
      for _ = 1, n do
        STUB.handlers.Tick({})
        local q = STUB.queue
        STUB.queue = {}
        STUB.inDefer = true
        for _, f in ipairs(q) do f() end
        STUB.inDefer = false
      end
    """.replace("local n = ...", f"local n = {int(n)}").replace("SESSION", "true" if session else "false"))
    return L.globals().STUB


def check_noesis_only_through_defer(env):
    """Old Script Extender (no Ext.UI.Defer): the client never touches the UI tree, logs one line naming v33, and
    the F6 window keeps ticking. With Ext.UI.Defer: the tree is touched only inside the deferred callback, and the
    paint walk reaches the item cells. Old SE with UnsafeUiOnOldSE = true: the walk runs (the opt-in works)."""
    fails = []
    ticks = 40
    scenarios = 0

    S = run_ticks(client_lua(env, defer=False), ticks)
    scenarios += 1
    if S.touches != 0:
        fails.append(f"no Ext.UI.Defer: the UI tree was touched {S.touches} times (must be 0)")
    notes = [p for p in S.prints.values() if "v33" in p]
    if len(notes) != 1:
        fails.append(f"no Ext.UI.Defer: {len(notes)} log lines name Script Extender v33 (want exactly 1)")
    if S.winTicks == 0:
        fails.append("no Ext.UI.Defer: the F6 window never ticked")

    S = run_ticks(client_lua(env, defer=True), ticks)
    scenarios += 1
    if S.outside != 0:
        fails.append(f"Ext.UI.Defer present: {S.outside} UI tree touches outside the deferred callback (must be 0)")
    if S.cells == 0:
        fails.append("Ext.UI.Defer present: the paint walk never reached an item cell")
    if any("v33" in p for p in S.prints.values()):
        fails.append("Ext.UI.Defer present: the old Script Extender line was logged anyway")

    S = run_ticks(client_lua(env, defer=False, settings={"UnsafeUiOnOldSE": True}), ticks)
    scenarios += 1
    if S.cells == 0:
        fails.append("no Ext.UI.Defer, UnsafeUiOnOldSE = true: the paint walk never reached an item cell")

    env.counts["scenarios"] = scenarios
    env.counts["ticks each"] = ticks
    if scenarios == 0:
        fails.append("nothing checked")
    return fails


# ================================================= 12. tooltip warnings: short, nothing lost, full text kept for F6
# The tooltip's advice text column, measured on in-game captures: about 520 px at 1080p, about 12 px per average
# lowercase letter of the tooltip font. Kept here on purpose instead of imported from tools/tooltip_warn.py, so a
# change to the pipeline's own measure cannot make this check agree with it.
TIP_LINE_UNITS = 43.0
TIP_MAX_LINES = 3


def _units(ch):
    if ch in "iljI.,:;!|'":
        return 0.45
    if ch in "ftr()[]/-":
        return 0.62
    if ch == " ":
        return 0.5
    if ch in "mwMW":
        return 1.45
    return 1.3 if ch.isupper() else 1.0


def tip_lines(text):
    lines, cur = 0, ""
    for word in text.split():
        nxt = word if not cur else cur + " " + word
        if cur and sum(map(_units, nxt)) > TIP_LINE_UNITS:
            lines, cur = lines + 1, word
        else:
            cur = nxt
    return lines + (1 if cur else 0)


# capitalised words that are not names (sentence starts and stock words of the warnings)
_NOT_NAMES = {
    "a", "act", "alternatives", "also", "an", "bug", "buy", "can", "companion", "dc", "freeing", "get", "getting",
    "guides", "high", "if", "it", "its", "kill", "killing", "looting", "lost", "mind", "missable", "must", "needs",
    "not", "one", "only", "opening", "pickpocket", "quest", "requires", "reward", "same", "she", "he", "story",
    "taking", "take", "that", "the", "theft", "they", "this", "under", "you", "yes", "breaking", "isn't", "steps",
    "vendor", "boss", "dark", "urge", "on", "or", "by", "from", "in", "for", "and", "to", "of", "story-locked",
    "npc", "win", "become", "else", "also", "then",
}
# kinds of cost: a short form has to keep each kind the full text names (any word of the kind will do)
_KINDS = {
    "crime": ("theft", "steal", "stole", "crime", "pickpocket"),
    "pickpocket": ("pickpocket",),
    "death": ("kill", "die", "dead", "death", "murder"),
    "loss": ("missable", "lost", "lose", "gone", "removes", "leaves", "closes", "fails", "exclusive", "only one",
             "get it first", "before"),
    "hostile": ("hostile", "alarm", "attack", "fight"),
    "story": ("story", "path"),
    "bug": ("bug", "breaks"),
}
_NUM_WORDS = {"one": "1", "two": "2", "three": "3", "third": "3", "3rd": "3", "six": "6"}
# names written two ways in the warnings (left = what may stand for the right)
_SAME_NAME = {"durge": "dark urge", "selune": "selûne"}


def warn_facts(text):
    """The facts a short warning must keep: names (capitalised words that are not stock words), numbers, acts and
    the kinds of cost. Returned as a set of strings."""
    t = (text or "").replace("’", "'").replace("Selûne", "Selune")
    facts = set()
    for m in re.finditer(r"\bAct (III|II|I)\b", t):
        facts.add("act " + m.group(1))
    t2 = re.sub(r"\bAct (III|II|I)\b", " ", t)
    t2 = re.sub(r"\bDark Urge\b", "Durge", t2)
    for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", t2):
        w = re.sub(r"'s$", "", w.split("-")[0]).strip("'")
        if w[:1].isupper() and w.lower() not in _NOT_NAMES and len(w) > 1:
            facts.add("name " + w.lower())
    low = t.lower()
    for n in re.findall(r"\b\d+", low):
        facts.add("number " + n)
    for word, n in _NUM_WORDS.items():
        if re.search(r"\b" + word + r"\b", low):
            facts.add("number " + n)
    for kind, words in _KINDS.items():
        if any(w in low for w in words):
            facts.add("kind " + kind)
    return facts


# A fact the short form may leave out because something it keeps stands for the same game event (fact -> pattern
# the short form must contain instead). Each pair is one story event the game ties together:
#   Last Light (Inn) falls exactly when Isobel dies or is taken (the pipeline's own condition text pairs them);
#   the Shar path is Shadowheart killing the Nightsong (the pipeline's condition text names it so; either
#   one stands for the other);
#   siding against the Emerald Grove is the goblin side, i.e. not the tiefling side.
_ISOBEL = r"\bIsobel (dies|is kidnapped)"
_SHAR = r"\bShadowheart kills the Nightsong"
IMPLIED = {
    "name last": _ISOBEL, "name light": _ISOBEL, "name inn": _ISOBEL,
    "name shar": _SHAR, "kind story": _SHAR + r"|\bShar path",
    "name shadowheart": r"\bShar path", "name nightsong": r"\bShar path",
    "name emerald": r"\btiefling side", "name grove": r"\btiefling side",
}


def lost_facts(full, short):
    lost = warn_facts(full) - warn_facts(short)
    return sorted(f for f in lost if not (f in IMPLIED and re.search(IMPLIED[f], short or "")))


def page_warnings(env):
    """stats id -> every warning text the Sets page data holds for it (data/scores/*.json), or None when the page
    data is not built here (CI: tracked files only)."""
    paths = [p for p in glob.glob(os.path.join(env.root, "data", "scores", "*.json"))
             if not os.path.basename(p).startswith("_") and os.path.basename(p) not in ("owners.json",
                                                                                         "name_matches.json")]
    if not paths:
        return None
    out = {}

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("sid"), str) and isinstance(o.get("warning"), str) and o["warning"]:
                out.setdefault(o["sid"], set()).add(o["warning"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for p in paths:
        with open(p, encoding="utf-8") as f:
            walk(json.load(f))
    return out


def check_tooltip_warnings(env):
    """Every item warning has a tooltip form (LootData tw) of at most 3 lines at the tooltip width that keeps every
    name, number, act and kind of cost of the full warning (LootData w); the full text stays in w (the F6 list) and
    in the Sets page data; the tooltip shows the short form, the F6 rows carry the full one."""
    L = env.lua()
    G = L.globals()
    items = G.LA.Data["items"]
    fails, n_warn, n_short = [], 0, 0
    by_sid = {}
    for i in range(1, len(items) + 1):
        it = items[i]
        w, tw = it.w or "", it.tw or ""
        if not w:
            if tw:
                fails.append(f"{it.id}: tooltip warning without a full warning")
            continue
        n_warn += 1
        by_sid[it.id] = (w, tw)
        if not tw:
            fails.append(f"{it.id}: no tooltip warning for '{w[:60]}'")
            continue
        if tw != w:
            n_short += 1
        lines = tip_lines(tw)
        if lines > TIP_MAX_LINES:
            fails.append(f"{it.id}: tooltip warning takes {lines} lines: '{tw}'")
        lost = lost_facts(w, tw)
        if lost:
            fails.append(f"{it.id}: tooltip warning loses {', '.join(lost)}: '{tw}' (full: '{w}')")
        if w.endswith("..."):
            fails.append(f"{it.id}: F6 warning is cut: '{w}'")
        if len(tw) > len(w):
            fails.append(f"{it.id}: tooltip warning is longer than the full text: '{tw}'")
    # the page data keeps the full text: no page warning is the shortened tooltip form
    pw = page_warnings(env)
    n_page = 0
    if pw is not None:
        for sid, (w, tw) in by_sid.items():
            for text in pw.get(sid, ()):
                n_page += 1
                if tw != w and text == tw:
                    fails.append(f"{sid}: the Sets page data holds the tooltip form '{tw}'")
                if text.endswith("...") and not w.endswith("..."):
                    fails.append(f"{sid}: the Sets page warning is cut: '{text}'")
    # what the mod shows: the tooltip text from the real Tooltip.lua, the F6 row text from Logic.lua
    chars = lua_dict(G.LA.Data.chars)
    n_tips = 0
    for char, cd in chars.items():
        for b in lua_list(cd.b):
            for act in ACTS:
                if b.a is None or b.a[act] is None:
                    continue
                res = G.LA.Logic.Recommend(char, ctx_for(L, char, b), state_for(L, chars, act, False), b.id, None)
                if res is None or res.rows is None:
                    continue
                G.LA.Tip.Apply(res)
                advice = G.LA.Tip.advice
                for r in lua_list(res.rows):
                    full = by_sid.get(r.id)
                    if full and (r.w or "") != full[0]:
                        fails.append(f"{char}.{b.id} act {act}: F6 row of {r.id} does not carry the full warning")
                    adv = advice[r.id]
                    if adv is None or not adv.warn:
                        continue
                    n_tips += 1
                    if full is None or adv.body != full[1]:
                        fails.append(f"{char}.{b.id} act {act}: tooltip of {r.id} shows '{adv.body}', not its "
                                     "tooltip warning")
                    elif tip_lines(adv.body) > TIP_MAX_LINES:
                        fails.append(f"{char}.{b.id} act {act}: tooltip of {r.id} takes {tip_lines(adv.body)} lines")
    env.counts["warnings"] = n_warn
    env.counts["shortened"] = n_short
    env.counts["tooltip warnings shown"] = n_tips
    env.counts["page warnings"] = n_page if pw is not None else "not built"
    if n_warn == 0 or n_tips == 0:
        fails.append(f"nothing checked: {n_warn} warnings, {n_tips} tooltip warnings shown")
    return sorted(set(fails))



# ================================================= 13. spoiler warning in every place a player meets Loot Advisor
# The wording is the spec, written here once and not imported from the mod or the page builders, so a changed or
# dropped copy anywhere fails. meta.lsx (the game's one-line mod description) carries the short form.
SPOILER = ("Spoiler warning: Loot Advisor names items, where they are and who carries them, and its notes reveal story "
           "outcomes (who can die, which side you take, endings).")
SPOILER_SHORT = "Contains spoilers"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_FILE = "LootAdvisor_settings.json"


def _flat(text):
    """Visible words only: no HTML / BBCode tags, no Markdown emphasis or quote marks, one space between words."""
    import html as h
    t = re.sub(r"<style>.*?</style>|<script.*?</script>", " ", text, flags=re.S)
    t = re.sub(r"<[^>]+>|\[/?[a-z*]+(?:=[^\]]*)?\]", " ", t)
    t = re.sub(r"(?m)^\s*>\s?", "", t).replace("**", "")
    return re.sub(r"\s+", " ", h.unescape(t)).strip()


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def spoiler_doc_places(docs=None):
    """[(place, function -> text that must hold the warning, wanted text)]. Every loader returns the part of the file
    where a reader meets the warning (the README's top, the Sets page header, the handbook's opening).
    docs: Build Advisor's docs_site folder (the handbook source and generator); default the sibling checkout."""
    docs = docs or os.path.join(os.path.dirname(REPO), "BuildAdvisor", "docs_site")

    def readme_top():
        return "\n".join(_read(REPO, "README.md").splitlines()[:12])

    def sets_page_header():
        m = re.search(r'<header class="topbar">.*?</header>',
                      _read(REPO, "LootAdvisor", "Mods", "LootAdvisor", "Page", "Sets.html"), re.S)
        return m.group(0) if m else ""

    def handbook_source():
        m = re.search(r'<section class="chapter" id="lootadvisor".*?</section>', _read(docs, "mods_docs.html"), re.S)
        return m.group(0) if m else ""

    def handbook_built():
        import importlib.util
        import sys
        spec = importlib.util.spec_from_file_location("bph_under_test", os.path.join(docs, "build_player_handbook.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, docs)
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(docs)
        html, _misses = mod.build("LootAdvisor", _read(docs, "mods_docs.html"))
        m = re.search(r'<header class="hero" id="start">.*?</header>', html, re.S)
        return m.group(0) if m else ""

    return [("README.md (top)", readme_top, SPOILER),
            ("package/INSTALL.md", lambda: _read(REPO, "package", "INSTALL.md"), SPOILER),
            ("nexus_description.bb", lambda: _read(REPO, "nexus_description.bb"), SPOILER),
            ("meta.lsx Description", meta_description, SPOILER_SHORT),
            ("Page/Sets.html header", sets_page_header, SPOILER),
            ("handbook source (Loot Advisor chapter)", handbook_source, SPOILER),
            ("built handbook (opening)", handbook_built, SPOILER)]


WINDOW_STUB = r"""
STUB = { files = {} }
local function el(kind, label)
  local e = { kind = kind, Label = label, children = {} }
  return setmetatable(e, { __index = function(_, k)
    if type(k) == "string" and k:sub(1, 3) == "Add" then
      return function(self, lbl)
        local c = el(k:sub(4), lbl)
        self.children[#self.children + 1] = c
        return c
      end
    end
    return ELEMENT[k]
  end })
end
ELEMENT = { SetColor = function() end, SetPos = function() end, SetSize = function() end,
            Destroy = function(self) self.destroyed = true end, Tooltip = function() return el("Tooltip") end }
Ext = { Utils = { MonotonicTime = function() return 0 end, Print = function() end, PrintError = function() end },
        IO = { SaveFile = function(n, s) STUB.files[n] = s; return true end, LoadFile = function(n) return STUB.files[n] end },
        Json = {},
        IMGUI = { NewWindow = function(t) return el("Window", t) end, GetViewportSize = function() return { 1920, 1080 } end } }
"""


def window_lua(env, settings_json=None):
    """A fresh Lua state with the mod's Common.lua + Window.lua on a stub IMGUI that records every element; the
    settings file is a JSON string (None = no file yet). env.lua_patches apply by file name."""
    from lupa import LuaRuntime
    L = LuaRuntime(unpack_returned_tuples=True)
    L.execute(WINDOW_STUB)
    G = L.globals()

    from lupa import lua_type

    def to_py(t):
        if lua_type(t) != "table":
            return t
        keys = list(t.keys())
        if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [to_py(t[k]) for k in sorted(keys)]
        return {k: to_py(t[k]) for k in keys}
    G.Ext.Json.Stringify = lambda t: json.dumps(to_py(t))
    G.Ext.Json.Parse = lambda s: L.table_from(json.loads(s))
    if settings_json is not None:
        G.STUB.files[SETTINGS_FILE] = settings_json
    for rel in ("Shared/Common.lua", "Client/Window.lua"):
        src = _read(env.mods_lua, *rel.split("/"))
        for old, new in env.lua_patches.get(os.path.basename(rel), []):
            if old not in src:
                raise RuntimeError(f"lua patch target not found in {rel}: {old[:60]!r}")
            src = src.replace(old, new)
        L.execute(src)
    L.execute("LA.Mod = { regionName = {} }")
    G.LA.LoadSettings()
    return L


def _header(G):
    """(visible header text, the hide button or None) of the F6 window as last rendered."""
    texts, button = [], None
    for c in lua_list(G.LA.Win.header.children):
        if c.kind == "Text" and c.Label:
            texts.append(str(c.Label))
        if c.kind == "Button" and "hide" in str(c.Label or "").lower():
            button = c
    return " ".join(texts), button


META_DESCRIPTION_MAX = 250   # Larian's Toolkit (mod.io publishing) caps the mod description at 250 characters


def meta_description():
    m = re.search(r'id="Description" type="LSString" value="([^"]*)"',
                  _read(REPO, "LootAdvisor", "Mods", "LootAdvisor", "meta.lsx"))
    return html.unescape(m.group(1)) if m else ""


def check_meta_description(env):
    """meta.lsx Description fits the Toolkit's 250 characters and names Script Extender."""
    text = getattr(env, "file_overrides", {}).get("meta.lsx Description")
    text = meta_description() if text is None else text
    env.counts["characters"] = len(text)
    fails = []
    if not text:
        fails.append("meta.lsx has no Description")
    if len(text) > META_DESCRIPTION_MAX:
        fails.append(f"meta.lsx Description is {len(text)} characters (the Toolkit keeps {META_DESCRIPTION_MAX})")
    if "Script Extender" not in text:
        fails.append("meta.lsx Description does not say it needs Script Extender")
    return fails


def check_spoiler_warning(env):
    """The spoiler warning is in the README (top), INSTALL.md, the Nexus text, meta.lsx (short form), the Sets page
    header and the Loot Advisor handbook (source chapter and the built handbook's opening). In the game the F6 window
    shows it at the top until the player hides it; hiding is saved in the settings file and holds in the next game,
    and a settings file from before the warning existed still shows it."""
    fails, n = [], 0
    overrides = getattr(env, "file_overrides", {})
    places = getattr(env, "spoiler_places", None)
    if places is None:
        places = spoiler_doc_places()
    for name, load, want in places:
        n += 1
        text = overrides[name] if name in overrides else load()
        if want not in _flat(text):
            fails.append(f"{name}: no spoiler warning ('{want[:40]}...')")

    n_game = 0
    if places:
        # first open with no settings file: waiting for a character, a character Loot Advisor does not cover, a result
        L = window_lua(env)
        G = L.globals()
        res_cases = [("waiting for a character", None),
                     ("not-covered character", L.table_from({"notCovered": True, "name": "Hireling"})),
                     ("normal result", L.table_from({"char": "gale", "act": 1, "rows": L.table_from({}),
                                                     "markers": L.table_from({}), "build": L.table_from({"n": "x"})}))]
        G.LA.Win.Toggle()
        for label, res in res_cases:
            n_game += 1
            G.LA.Result = res
            G.LA.Win.Render(res)
            text, button = _header(G)
            if SPOILER not in text:
                fails.append(f"F6 window, first open ({label}): no spoiler warning at the top")
            if button is None or button.OnClick is None:
                fails.append(f"F6 window, first open ({label}): no button to hide the warning")
        _text, button = _header(G)
        if button is not None and button.OnClick is not None:
            button.OnClick()
            n_game += 1
            if SPOILER in _header(G)[0]:
                fails.append("F6 window: the warning is still shown after the player hid it")
            saved = G.STUB.files[SETTINGS_FILE]
            if not saved or json.loads(saved).get("SpoilerNoticeSeen") is not True:
                fails.append(f"F6 window: hiding the warning did not save it in {SETTINGS_FILE} ({saved!r})")
            else:
                # next game: the saved file is read at start and the window opens without the warning
                G2 = window_lua(env, saved).globals()
                G2.LA.Win.Toggle()
                n_game += 1
                if SPOILER in _header(G2)[0]:
                    fails.append("F6 window, next game: the warning is back although the player hid it")
        # a settings file written before the warning existed (other keys only) still shows it
        G3 = window_lua(env, json.dumps({"Enabled": True, "Hotkey": "F6"})).globals()
        G3.LA.Win.Toggle()
        n_game += 1
        if SPOILER not in _header(G3)[0]:
            fails.append("F6 window: a settings file from before the warning hides it")
    env.counts["places"] = n
    env.counts["F6 window cases"] = n_game
    if n == 0:
        fails.append("nothing checked: no place listed for the spoiler warning")
    return fails


# ================================================= 14. map markers for everyone (party, camp, companions who may join)
# Expectations: class levels and main abilities from Builds.lua (tests/gamedata.py's own reader), the roster rule as
# the player was promised it (party incl. other players' characters, camp, companions who may still join; the dead and
# the ones gone for good left out), and set arithmetic over each person's own markers.
def _lua_classes(L, cl):
    return L.table_from({"classes": [{"name": c, "level": n} for c, n in sorted(cl.items())]}, recursive=True)


def _pool(G):
    """[(origin, build)] in LootData, with the build's class levels as LootData lists them."""
    out = []
    for ck in ("astarion", "gale", "karlach", "laezel", "shadowheart", "wyll", "darkurge"):
        cd = G.LA.Data.chars[ck]
        for b in lua_list(cd.b if cd is not None else None):
            out.append((ck, b, lua_dict(b.cl)))
    return out


def _main_of(G, ba, ck, bid):
    if bid in ba and ba[bid]["main"]:
        return ba[bid]["main"]
    info = G.LA.Mod.builds[ck]
    return info[bid].main if info is not None and info[bid] is not None else None


def check_build_for_everyone(env):
    """A Tav / hireling with exactly a Build Advisor build's class levels gets a build with those class levels; with no
    class in common with any scored build, a build whose main ability is the character's highest. A companion with no
    class levels to read (not loaded) goes through its first Build Advisor build; an origin stays among its own."""
    L = env.lua()
    G = L.globals()
    ba = gamedata.builds_lua_levels(env.builds_lua)
    _b, origins = gamedata.builds_lua(env.builds_lua)
    pool = _pool(G)
    fails, n_exact, n_main, n_lazy = [], 0, 0, 0
    for bid, x in ba.items():
        exact = [(ck, b) for ck, b, cl in pool if cl == x["cl"]]
        overlap = any(set(cl) & set(x["cl"]) for _ck, _b2, cl in pool)
        ab = {k: 10 for k in ("STR", "DEX", "CON", "INT", "WIS", "CHA")}
        ab[x["main"]] = 17
        ctx = L.table_from({"classes": [{"name": c, "level": n} for c, n in sorted(x["cl"].items())],
                            "abilities": ab}, recursive=True)
        b, ck, _why = G.LA.Logic.BuildFor(L.table_from({"key": "p_" + bid, "ctx": ctx}))[:3]
        if b is None:
            fails.append(f"a Tav with {bid}'s class levels: no build")
            continue
        if exact:
            n_exact += 1
            if lua_dict(b.cl) != x["cl"]:
                fails.append(f"a Tav with {bid}'s class levels {x['cl']}: got {ck}.{b.id} {lua_dict(b.cl)}")
        elif not overlap:
            n_main += 1
            got = _main_of(G, ba, ck, b.id)
            if got != x["main"]:
                fails.append(f"a Tav with {bid}'s classes (none scored), main {x['main']}: got {ck}.{b.id} (main {got})")
    # companions without class levels to read: their first Build Advisor build stands in
    for key, ids in origins.items():
        if key == "generic" or not ids or ids[0] not in ba:
            continue
        x = ba[ids[0]]
        b, ck, _why = G.LA.Logic.BuildFor(L.table_from({"key": key}))[:3]
        n_lazy += 1
        if b is None:
            fails.append(f"{key} (not loaded): no build")
            continue
        exact = [1 for _ck, _b2, cl in pool if cl == x["cl"]]
        own = G.LA.Data.chars[key] is not None
        if own and ck != key:
            fails.append(f"{key} (not loaded): a build of {ck}, not one of its own")
        if exact and lua_dict(b.cl) != x["cl"]:
            fails.append(f"{key} (not loaded, Build Advisor {ids[0]} {x['cl']}): got {ck}.{b.id} {lua_dict(b.cl)}")
        elif not any(set(cl) & set(x["cl"]) for _ck, _b2, cl in pool) and _main_of(G, ba, ck, b.id) != x["main"]:
            fails.append(f"{key} (not loaded, Build Advisor {ids[0]}, main {x['main']}): got {ck}.{b.id}")
    env.counts["exact class levels"] = n_exact
    env.counts["no class in common (main ability)"] = n_main
    env.counts["companions not loaded"] = n_lazy
    if n_exact == 0 or n_main == 0 or n_lazy == 0:
        fails.append(f"nothing checked: {n_exact} exact, {n_main} main-ability, {n_lazy} not-loaded cases")
    return fails


ROSTER_PEOPLE = [  # read from the game: party (DB_Players, other players' characters too) + camp
    {"uuid": "u-gale", "key": "gale", "name": "Gale", "inParty": True},
    {"uuid": "u-tav", "name": "Tav", "inParty": True},
    {"uuid": "u-karlach", "key": "karlach", "name": "Karlach", "inParty": True},   # another player's character
    {"uuid": "u-wyll", "key": "wyll", "name": "Wyll", "inParty": False},
    {"uuid": "u-hire", "name": "Hireling", "inParty": False},
    {"uuid": "u-laezel", "key": "laezel", "name": "Lae'zel", "inParty": False},
]
ROSTER_COMP = {  # story state of every companion
    "gale": {"team": True, "party": True}, "karlach": {"team": True, "party": True},
    "wyll": {"team": True}, "laezel": {"team": True, "dead": True},
    "astarion": {}, "shadowheart": {"gone": True}, "halsin": {}, "jaheira": {"gone": True},
    "minsc": {"dead": True}, "minthara": {},
}
ROSTER_WANT = {"party": {"Gale", "Tav", "Karlach"}, "camp": {"Wyll", "Hireling"},
               "future": {"Astarion", "Halsin", "Minthara"}}


def check_roster(env):
    """Who gets markers: the active party (other players' characters too), the camp, and every companion who may
    still join; the dead and the ones gone for good are left out, and the Dark Urge never 'joins later'."""
    L = env.lua()
    G = L.globals()
    state = L.table_from({"comp": ROSTER_COMP}, recursive=True)
    roster = [r for r in lua_list(G.LA.Logic.Roster(L.table_from(ROSTER_PEOPLE, recursive=True), state))]
    got = {"party": set(), "camp": set(), "future": set()}
    fails = []
    for r in roster:
        kind = "party" if r.party else "future" if r.future else "camp" if r.camp else "?"
        got.setdefault(kind, set()).add(str(r.name))
    for kind, want in ROSTER_WANT.items():
        if got.get(kind, set()) != want:
            fails.append(f"{kind}: {sorted(got.get(kind, set()))}, want {sorted(want)}")
    names = {str(r.name) for r in roster}
    for lost in ("Lae'zel", "Shadowheart", "Jaheira", "Minsc", "The Dark Urge"):
        if lost in names:
            fails.append(f"{lost} is on the roster (dead, gone for good or never a companion to join)")
    env.counts["people on the roster"] = len(roster)
    if not roster:
        fails.append("nothing checked: empty roster")
    return fails


def _markers_scene(L, G):
    """Act 1 in the region with the most act-1 markers; Gale (selected) and Karlach in the party, Wyll in camp,
    Astarion and Halsin may still join. -> (state, people with their own Recommend results)"""
    count = {}
    for _sid, ms in lua_dict(G.LA.Mod.markers).items():
        for m in lua_list(ms):
            if m.a == 1:
                count[m.r] = count.get(m.r, 0) + 1
    region = max(count, key=count.get)
    comp = {"gale": {"team": True, "party": True}, "karlach": {"team": True, "party": True},
            "wyll": {"team": True, "party": False}, "astarion": {}, "halsin": {}}
    state = L.table_from({"act": 1, "region": region, "durge": False, "paths": {}, "comp": comp, "owned": {},
                          "markerPos": {}}, recursive=True)
    people = []
    for key, name, party, sel in (("gale", "Gale", True, True), ("karlach", "Karlach", True, False),
                                  ("wyll", "Wyll", False, False), ("astarion", "Astarion", False, False),
                                  ("halsin", "Halsin", False, False)):
        b, _ck, why = G.LA.Logic.BuildFor(L.table_from({"key": key}))[:3]
        opts = None if G.LA.Data.chars[key] is not None else L.table_from({"build": b, "why": why})
        res = G.LA.Logic.Recommend(key, L.table_from({"name": name}), state, None, None, opts)
        people.append({"key": key, "name": name, "party": party, "selected": sel, "res": res})
    return state, region, people


def check_markers_everyone(env):
    """One marker per spot for everyone on the roster, labelled with every name it is for; the filter keeps the party
    or only the selected character; the selected character's markers keep their rank and only they get the
    off-screen arrows (client: marker ranks and the arrow pick)."""
    L = env.lua()
    G = L.globals()
    _state, region, people = _markers_scene(L, G)
    own = {p["name"]: {} for p in people}
    for p in people:
        for m in lua_list(p["res"].markers):
            r = own[p["name"]].get(m.m)
            own[p["name"]][m.m] = min(r, m.rank) if r is not None else m.rank
    lp = L.table_from([dict(p) for p in people])
    fails, n_shared = [], 0
    merged = {}
    for flt in ("all", "party", "selected"):
        out = lua_list(G.LA.Logic.MergeMarkers(lp, flt))
        ids = [m.m for m in out]
        if len(ids) != len(set(ids)):
            fails.append(f"filter {flt}: {len(ids) - len(set(ids))} marker spots listed twice")
        keep = [p for p in people if p["selected"] or flt == "all" or (flt == "party" and p["party"])]
        want = set().union(*(set(own[p["name"]]) for p in keep))
        if set(ids) != want:
            fails.append(f"filter {flt}: {len(set(ids) - want)} extra, {len(want - set(ids))} missing marker spots")
        merged[flt] = out
    allwho = {}
    for m in merged["all"]:
        who = set(lua_list(m.who))
        allwho[m.m] = m.who
        want = {n for n, ms in own.items() if m.m in ms}
        if who != want:
            fails.append(f"{m.m}: for {sorted(who)}, want {sorted(want)}")
        if len(want) > 1:
            n_shared += 1
        sel_rank = own["Gale"].get(m.m)
        if bool(m.sel) != (sel_rank is not None):
            fails.append(f"{m.m}: selected flag {bool(m.sel)}, Gale's marker: {sel_rank is not None}")
        elif sel_rank is not None and m.rank != sel_rank:
            fails.append(f"{m.m}: rank {m.rank}, Gale's rank {sel_rank}")
    lab_who = L.table_from(allwho)
    for m in merged["all"]:
        label = str(G.LA.MarkerLabel(m.entries, None, lab_who))
        for e in lua_list(m.entries):
            if str(e.n) not in label:
                fails.append(f"{m.m}: label lacks the item {e.n}")
            for w in lua_list(e.who):
                if str(w) not in label:
                    fails.append(f"{m.m}: label lacks {w} ('{label[:80]}')")
        # the game's map tooltip cuts a line off past about 48 characters: long name lists wrap
        width = int(G.LA.LABEL_WIDTH)
        for line in label.split("\n"):
            # (one long item or character name alone on a line cannot be split)
            if len(line) > width and ", " in line.rstrip(","):
                fails.append(f"{m.m}: label line longer than {width} characters: '{line}'")
    long = str(G.LA.MarkerLabel(L.table_from({1: L.table_from({"n": "Helldusk Gloves", "who": L.table_from(
        {1: "The Dark Urge", 2: "Astarion", 3: "Shadowheart", 4: "Minsc", 5: "Jaheira"})})}), None,
        L.table_from({"a": L.table_from({1: "x", 2: "y"})})))
    if max(len(x) for x in long.split("\n")) > int(G.LA.LABEL_WIDTH) or "Jaheira" not in long:
        fails.append(f"a five-name label is not wrapped: {long!r}")
    # client: ranks of the merged markers and the off-screen arrow pick
    CL = client_lua(env, defer=True)
    C = CL.globals()
    plain = [{"m": m.m, "h": m.h, "rank": m.rank, "slot": m.slot, "sel": bool(m.sel), "who": lua_list(m.who)}
             for m in merged["all"]]
    C.LA.OnResult(CL.table_from({"markers": plain, "rows": [], "frames": {}}, recursive=True))
    others = int(C.LA.OTHERS) * 100
    n_rank = 0
    for m in merged["all"]:
        rk = C.LA.MarkerRank[m.h]
        n_rank += 1
        if rk is None or (rk < others) != bool(m.sel):
            fails.append(f"{m.m}: client rank {rk} (selected: {bool(m.sel)})")
    off = [{"rk": r} for r in (others + 100, 101, 205, others + 101, 102, others + 50, others + 7)]
    keep = C.LA.Paint.ArrowPicks(CL.table_from(off, recursive=True), 5)
    srt = [o["rk"] for o in sorted(off, key=lambda o: o["rk"])]
    kept = [srt[i - 1] for i in range(1, len(srt) + 1) if keep[i]]
    want = sorted(r for r in srt if r < others)[:5]
    if kept != want:
        fails.append(f"off-screen arrows kept for ranks {kept}, want the selected character's best 5 {want}")
    env.counts["region"] = region
    env.counts["marker spots (all)"] = len(merged["all"])
    env.counts["spots for 2+ characters"] = n_shared
    env.counts["client ranks"] = n_rank
    if not merged["all"] or n_shared == 0 or len(merged["selected"]) == len(merged["all"]):
        fails.append(f"nothing checked: {len(merged['all'])} spots, {n_shared} shared, "
                     f"{len(merged['selected'])} for the selected character")
    return sorted(set(fails))


# ================================================= 15. tie picks (exact ties between party members)
def _ties_from_data(env):
    """{stats id: [tie members]} read from LootData.lua's text (owners o + tied ot), not through the mod's Lua."""
    out = {}
    for p in (os.path.join(env.root, "data", "scores", "lua", "LootData.lua"),):
        src = open(p, encoding="utf-8").read()
        for m in re.finditer(r'\{id="([^"]+)",[^\n]*?\bo=\{([^}]*)\},ot=\{([^}]*)\}', src):
            ot = re.findall(r'"(\w+)"', m.group(3))
            if ot:
                mem = []
                for c in re.findall(r'"(\w+)"', m.group(2)) + ot:
                    if c not in mem:
                        mem.append(c)
                out[m.group(1)] = mem
    return out


def check_tie_picks(env):
    """Two tie members in the party -> an open tie (both see a shared pick); a saved pick gives it to that one (the
    other sees 'better on', also when the party already owns it); the one wearing it keeps it whatever the pick; a pick outlives a party swap and is not
    asked again; a tie among others while the picked one is away is a new tie; camp members never make a tie."""
    L = env.lua()
    G = L.globals()
    ties = _ties_from_data(env)
    chars = list(lua_dict(G.LA.Data.chars))
    fails, n = [], {"ties": 0, "rows": 0, "swaps": 0, "new ties": 0}

    def state(party, picks=None, wear=None, durge=False):
        comp = {c: {"team": True, "party": c in party, "dead": False} for c in chars if c != "darkurge"}
        return L.table_from({"act": 1, "region": "", "durge": durge, "paths": {}, "comp": comp, "owned": {},
                             "markerPos": {}, "tiePicks": picks or {}, "wear": wear or {}}, recursive=True)

    def tie(st, sid):
        return G.LA.Logic.Ties(st)[sid]

    where = {}
    for char in chars:
        cd = G.LA.Data.chars[char]
        for b in lua_list(cd.b):
            for act in ACTS:
                a = b.a[act] if b.a is not None else None
                for _slot, pair in (lua_dict(a.best).items() if a is not None and a.best is not None else []):
                    for i in lua_list(pair):
                        if i:
                            where.setdefault((G.LA.Data["items"][i].id, char), (b, act))
    for sid, mem in ties.items():
        mem = [c for c in mem if c != "darkurge"]
        if len(mem) < 2:
            continue
        a, b = mem[0], mem[1]
        n["ties"] += 1
        t = tie(state({a, b}), sid)
        if t is None or t.pick is not None or set(lua_list(t.cands)) != {a, b}:
            fails.append(f"{sid}: {a} and {b} in the party: tie {None if t is None else lua_list(t.cands)}, "
                         f"pick {None if t is None else t.pick}")
        t = tie(state({a, b}, picks={sid: a}), sid)
        if t is None or t.pick != a or t.by != "pick":
            fails.append(f"{sid}: picked {a}: got {None if t is None else (t.pick, t.by)}")
        t = tie(state({a, b}, picks={sid: a}, wear={sid: b}), sid)
        if t is None or t.pick != b or t.by != "wear":
            fails.append(f"{sid}: {b} wears it, pick {a}: got {None if t is None else (t.pick, t.by)}")
        # party swap: the picked one goes to camp (no tie: the other has it), comes back (the pick holds)
        n["swaps"] += 1
        if tie(state({b}, picks={sid: a}), sid) is not None:
            fails.append(f"{sid}: {a} in camp, only {b} in the party: still a tie")
        t = tie(state({a, b}, picks={sid: a}), sid)
        if t is None or t.pick != a:
            fails.append(f"{sid}: {a} back in the party: pick {None if t is None else t.pick}, want {a} (not asked again)")
        if len(mem) >= 3:
            c = mem[2]
            n["new ties"] += 1
            t = tie(state({b, c}, picks={sid: a}), sid)
            if t is None or t.pick is not None:
                fails.append(f"{sid}: {a} picked but away, {b} and {c} in the party: want a new open tie, got "
                             f"{None if t is None else t.pick}")
        # what the two see in their own rows
        for viewer, other in ((a, b), (b, a)):
            if (sid, viewer) not in where:
                continue
            bb, act = where[(sid, viewer)]

            def row(st):
                res = G.LA.Logic.Recommend(viewer, ctx_for(L, viewer, bb), st, bb.id, None)
                return next((r for r in lua_list(res.rows) if r.id == sid), None)
            st0 = state({a, b})
            st0.act = act
            r = row(st0)
            if r is None or r.s in ("onlyowned", "closed", "owned"):
                continue
            n["rows"] += 1
            if r.s == "better" or other not in lua_list(r.shared):
                fails.append(f"{sid}: open tie, {viewer} sees {r.s} / shared {lua_list(r.shared)}")
            st1 = state({a, b}, picks={sid: other})
            st1.act = act
            r = row(st1)
            if r is not None and not (r.s == "better" and r.better == other):
                fails.append(f"{sid}: picked {other}, {viewer} sees {r.s} (better {r.better})")
            # the party already owns it: a settled tie still sends the other one to their next best
            st1o = state({a, b}, picks={sid: other})
            st1o.act = act
            st1o.owned = L.table_from({sid: 1})
            r = row(st1o)
            if r is not None and not (r.s == "better" and r.better == other):
                fails.append(f"{sid}: owned, picked {other}, {viewer} sees {r.s} (better {r.better})")
            st2 = state({a, b}, picks={sid: viewer})
            st2.act = act
            r = row(st2)
            if r is not None and (r.s == "better" or lua_list(r.shared)):
                fails.append(f"{sid}: picked {viewer}, {viewer} sees {r.s} / shared {lua_list(r.shared)}")
    for k, v in n.items():
        env.counts[k] = v
    if n["ties"] == 0 or n["rows"] == 0 or n["new ties"] == 0:
        fails.append(f"nothing checked: {n}")
    return fails


TIES_NODE = r"""
const T = require(process.argv[1]);
const inP = (s) => (c) => s.includes(c);
const it = { o: ["gale"], ot: ["gale", "wyll", "karlach"] };
const out = {
  open: T.contest("gale", it, inP(["gale", "wyll"]), null, null),
  page: T.contest("gale", it, inP(["gale", "wyll"]), null, "wyll"),
  game: T.contest("gale", it, inP(["gale", "wyll"]), { c: "gale", by: "pick" }, "wyll"),
  wear: T.contest("wyll", it, inP(["gale", "wyll"]), { c: "wyll", by: "wear" }, "gale"),
  alone: T.contest("wyll", it, inP(["wyll", "astarion"]), null, "gale"),
  away: T.contest("karlach", it, inP(["gale", "wyll"]), null, null),
  awayPick: T.contest("wyll", it, inP(["wyll", "karlach"]), { c: "gale", by: "pick" }, "gale"),
  none: T.contest("gale", { o: ["gale"], ot: [] }, inP(["gale", "wyll"]), null, null),
};
console.log(JSON.stringify(out));
"""
TIES_WANT = {  # (k, pick, by) per scenario: the game's answer wins, then the page's pick, else ask
    "open": ("shared", None, None), "page": ("give", "wyll", "page"), "game": ("free", "gale", "game"),
    "wear": ("free", "wyll", "wear"), "alone": ("free", None, None), "away": ("give", None, None),
    "awayPick": ("shared", None, None), "none": ("free", None, None),
}


def check_page_tie_picks(env):
    """The Sets page's tie logic (tools/sets_ship/ties.js, run in node): the game's pick or wearer wins over a pick
    made on the page, the page's pick is used while the game has none, fewer than two tie members in the party is no
    tie, and a pick for someone who is away asks again."""
    import subprocess
    src = getattr(env, "file_overrides", {}).get("ties.js")
    path = os.path.join(REPO, "tools", "sets_ship", "ties.js")
    tmp = None
    if src is not None:
        tmp = tempfile.mkdtemp(prefix="la_ties_")
        path = os.path.join(tmp, "ties.js")
        open(path, "w", encoding="utf-8").write(src)
    try:
        r = subprocess.run(["node", "-e", TIES_NODE, os.path.abspath(path)], capture_output=True, text=True,
                           timeout=60)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if r.returncode != 0:
        return ["node failed: " + (r.stderr or r.stdout)[-300:]]
    got = json.loads(r.stdout)
    fails = []
    for k, (want_k, pick, by) in TIES_WANT.items():
        g = got.get(k) or {}
        if (g.get("k"), g.get("pick"), g.get("by")) != (want_k, pick, by):
            fails.append(f"{k}: got {(g.get('k'), g.get('pick'), g.get('by'))}, want {(want_k, pick, by)}")
    env.counts["scenarios"] = len(TIES_WANT)
    return fails


# ================================================= 15b. an exact tie's owner has an alternative too
# The owner keeps a tied item only until the player gives it to another tied character (a pick, or the one wearing
# it); then the owner's sets need an alternative for that slot, as the other tied characters' sets have one.
def _tie_alt_rule(entries):
    """entries: [(item, character, is owner, has alternative)] for tied items in a tied character's set.
    -> (failures, counts). Some slots have no free alternative at all (a barbarian's only useful bows can all belong
    to others), for owners and the other tied characters alike; so the owners' share of entries with an alternative
    must be at least half the others' share. The bug this guards (owners never get one) makes it 0."""
    n = {True: [0, 0], False: [0, 0]}
    for _sid, _c, owner, alt in entries:
        n[bool(owner)][0] += 1
        n[bool(owner)][1] += bool(alt)
    own = n[True][1] / n[True][0] if n[True][0] else 0.0
    oth = n[False][1] / n[False][0] if n[False][0] else 0.0
    fails = []
    if not n[True][0] or own < 0.5 * oth:
        fails.append(f"owners of tied items: {n[True][1]} of {n[True][0]} set entries have an alternative, the other "
                     f"tied characters {n[False][1]} of {n[False][0]}")
    return fails, {"tied items": len({e[0] for e in entries}), "owner entries with one": f"{n[True][1]}/{n[True][0]}",
                   "others": f"{n[False][1]}/{n[False][0]}"}


def check_tie_owner_alternative_scores(env):
    """The scorer gives the owner of an exactly tied item an alternative in its sets (party_alt) without marking the
    item as a party conflict there."""
    sc = env.scores()
    owners = json.load(open(os.path.join(env.root, "data", "scores", "owners.json"), encoding="utf-8"))
    tied = {}
    for g in owners.values():
        if g.get("kind") == "unique" and g.get("exact_tie") and g.get("owners"):
            for sid in g["items"]:
                tied[sid] = (g["owners"][0], set(g.get("tied") or []))
    entries, fails = [], []
    for cid, c in sc.items():
        for bo in c["builds"].values():
            for sts in bo["sets"].values():
                for st in sts:
                    for sl, it in st["items"].items():
                        if it["sid"] not in tied or cid not in tied[it["sid"]][1]:
                            continue
                        own = tied[it["sid"]][0] == cid
                        entries.append((it["sid"], cid, own, bool(it.get("party_alt"))))
                        if own and (it.get("owner") or "party conflict" in (it.get("warn_types") or [])):
                            fails.append(f"{st['id']} {sl}: {it['sid']} is the owner's, but marked as a party conflict")
    f2, counts = _tie_alt_rule(entries)
    env.counts.update(counts)
    if not tied:
        fails.append("no exact ties in owners.json (nothing to check)")
    return sorted(set(fails)) + f2


check_tie_owner_alternative_scores.local_only = True


def _page_data(env):
    src = getattr(env, "file_overrides", {}).get("Sets.html")
    if src is None:
        src = _read(REPO, "LootAdvisor", "Mods", "LootAdvisor", "Page", "Sets.html")
    m = re.search(r'<script id="la-data" type="application/json">(.*?)</script>', src, re.S)
    return json.loads(m.group(1)) if m else None


def check_tie_owner_alternative_swap(env):
    """F6 (LootData + Logic.lua) and the Sets page data: the owner's sets carry an alternative for an exactly tied
    item, and when the tie goes to another tied party member, the owner's set row shows the alternative instead."""
    L = env.lua()
    G = L.globals()
    ties = _ties_from_data(env)
    data = G.LA.Data
    chars = list(lua_dict(data.chars))
    fails, entries, swaps = [], [], 0

    def state(party, picks):
        comp = {c: {"team": True, "party": c in party, "dead": False} for c in chars if c != "darkurge"}
        return L.table_from({"act": 1, "region": "", "durge": False, "paths": {}, "comp": comp, "owned": {},
                             "markerPos": {}, "tiePicks": picks, "wear": {}}, recursive=True)
    for char in chars:
        for b in lua_list(data.chars[char].b):
            for act in ACTS:
                a = b.a[act] if b.a is not None else None
                if a is None or a.sets is None:
                    continue
                for st in lua_list(a.sets):
                    for slot, idx in lua_dict(st.it).items():
                        sid = data["items"][idx].id
                        mem = ties.get(sid) or []
                        if char not in mem:
                            continue
                        pa = st.pa[slot] if st.pa is not None else None
                        own = mem[0] == char
                        entries.append((sid, char, own, bool(pa)))
                        other = next((c for c in mem if c != char and c != "darkurge"), None)
                        if not (own and pa and other and char != "darkurge") or swaps >= 40:
                            continue
                        # an earlier-act item, a Dark Urge or an owned upgrade decides the slot before the tie
                        if any(st[f] is not None and (slot in lua_list(st[f]) or st[f][slot] is not None)
                               for f in ("ow", "ca", "oa")):
                            continue
                        # the tie goes to the other one: the owner's set row is the alternative now
                        s1 = state({char, other}, {sid: other})
                        s1.act = act
                        res = G.LA.Logic.Recommend(char, ctx_for(L, char, b), s1, b.id, None)
                        rows = lua_list(res.rows)
                        alt_sets = [lua_list(r.sets) for r in rows if r.i == pa and r.slot == slot]
                        mine_sets = [lua_list(r.sets) for r in rows if r.i == idx and r.slot == slot]
                        swaps += 1
                        if not any(st.n in s for s in alt_sets) or any(st.n in s for s in mine_sets):
                            fails.append(f"{char} {b.id} act {act} '{st.n}' {slot}: {sid} given to {other}, the set "
                                         f"row is not the alternative")
    f2, counts = _tie_alt_rule(entries)
    fails += f2
    env.counts.update({"F6 " + k: v for k, v in counts.items()})
    env.counts["swaps"] = swaps
    if swaps == 0:
        fails.append("no owner set swapped to its alternative (nothing checked)")
    # the Sets page reads the same data from its own copy
    D = _page_data(env)
    if D is None:
        return fails + ["Page/Sets.html: no page data found"]
    pentries = []
    for c in D["chars"]:
        for sets in c["sets"].values():
            for s in sets:
                for _sl, e in s["slots"].items():
                    e = D["E"][e] if isinstance(e, int) else e
                    it = D["items"].get(e["sid"]) or {}
                    if not it.get("ot"):
                        continue
                    mem = list(dict.fromkeys((it.get("o") or []) + it["ot"]))
                    if c["id"] in mem:
                        pentries.append((e["sid"], c["id"], c["id"] == (it.get("o") or [None])[0], bool(e.get("pa"))))
    f3, counts = _tie_alt_rule(pentries)
    env.counts.update({"page " + k: v for k, v in counts.items()})
    return fails + ["Sets page: " + f for f in f3]


TIE_SAY_NODE = r"""
const T = require(process.argv[1]);
const N = { astarion: "Astarion", darkurge: "The Dark Urge", gale: "Gale", wyll: "Wyll" };
const nm = (c) => N[c] || c;
const inP = (s) => (c) => s.includes(c);
const it = { o: ["astarion"], ot: ["astarion", "darkurge"] };
const it3 = { o: ["gale"], ot: ["gale", "wyll", "astarion"] };
const itGW = { o: ["gale"], ot: ["gale", "wyll"] };
console.log(JSON.stringify({
  page: T.say(it, null, nm),
  picked: T.say(it, T.contest("astarion", it, inP(["astarion", "darkurge"]), { c: "darkurge", by: "pick" }, null), nm),
  wearer: T.say(it, T.contest("darkurge", it, inP(["astarion", "darkurge"]), { c: "darkurge", by: "wear" }, null), nm),
  open: T.say(it, T.contest("astarion", it, inP(["astarion", "darkurge"]), null, null), nm),
  alone: T.say(it, T.contest("astarion", it, inP(["darkurge"]), null, null), nm),
  three: T.say(it3, null, nm),
  none: T.say({ o: ["gale"], ot: [] }, null, nm),
  wornCamp: T.say(it, T.contest("astarion", it, inP(["astarion"]), null, null), nm, { c: "darkurge", name: "Vex" }),
  wornOverPick: T.say(it, T.contest("astarion", it, inP(["astarion", "darkurge"]), null, "astarion"), nm,
                      { c: "darkurge", name: "Vex" }),
  wornOutside: T.say(itGW, T.contest("astarion", itGW, inP(["astarion", "darkurge"]), null, null), nm,
                     { c: "darkurge", name: "Vex" }),
  wornTav: T.say(itGW, null, nm, { c: null, name: "Tav" }),
}));
"""
TIE_SAY_WANT = {
    "page": "Equal for Astarion and The Dark Urge; Astarion keeps it",
    "picked": "Equal for The Dark Urge and Astarion; The Dark Urge keeps it",
    "wearer": "Equal for The Dark Urge and Astarion; The Dark Urge keeps it",
    "open": "Equal for Astarion and The Dark Urge; pick who gets it",
    "alone": "Equal for The Dark Urge and Astarion; The Dark Urge keeps it",
    "three": "Equal for Gale, Wyll and Astarion; Gale keeps it",
    "none": "",
    "wornCamp": "Equal for The Dark Urge and Astarion; The Dark Urge keeps it",
    "wornOverPick": "Equal for The Dark Urge and Astarion; The Dark Urge keeps it",
    "wornOutside": "Equal for Gale and Wyll; The Dark Urge wears it",
    "wornTav": "Equal for Gale and Wyll; Tav wears it",
}


def check_tie_wording(env):
    """An exact tie is worded "Equal for X and Y; X keeps it" (X = the tie member wearing it, party or camp, else
    whoever the game / the page gave it to, else the owner; someone outside the tie wearing it: "...; W wears it"):
    the Sets page (tools/sets_ship/ties.js say(), run in node; app.js uses it for the item cards and their
    labels) and the F6 list (Window.lua) for a settled tie. app.js never words a tie as "gets more from it"."""
    import subprocess
    src = getattr(env, "file_overrides", {}).get("ties.js")
    path = os.path.join(REPO, "tools", "sets_ship", "ties.js")
    tmp = None
    if src is not None:
        tmp = tempfile.mkdtemp(prefix="la_tiesay_")
        path = os.path.join(tmp, "ties.js")
        open(path, "w", encoding="utf-8").write(src)
    try:
        r = subprocess.run(["node", "-e", TIE_SAY_NODE, os.path.abspath(path)], capture_output=True, text=True,
                           timeout=60)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if r.returncode != 0:
        return ["node failed: " + (r.stderr or r.stdout)[-300:]]
    got = json.loads(r.stdout)
    fails = [f"{k}: {got.get(k)!r}, want {v!r}" for k, v in TIE_SAY_WANT.items() if got.get(k) != v]
    # the item card label: a tie's wording first, the "gets more" sentence only for other contested items
    app = getattr(env, "file_overrides", {}).get("app.js") or _read(REPO, "tools", "sets_artifact", "app.js")
    lab = re.search(r'if \(t\.party\) \{[^\n]*say\.push\(([^\n]*)\); \}', app)
    if not lab or not lab.group(1).startswith("tieSay("):
        fails.append("app.js: the item card label does not use the tie wording first")
    # F6: a settled tie's status
    L = window_lua(env)
    G = L.globals()
    G.LA.CHAR_NAME = L.table_from({"astarion": "Astarion", "darkurge": "The Dark Urge"})
    res = L.table_from({"char": "astarion", "act": 1, "build": {"n": "x"}, "markers": [], "roster": [], "ties": [],
                        "rows": [{"i": 1, "id": "SID_TIE", "n": "Ambusher", "slot": "MainHand", "rank": 0,
                                  "s": "better", "better": "darkurge", "picked": "pick", "sets": ["Set A"]}]},
                       recursive=True)
    G.LA.Settings.SpoilerNoticeSeen = True
    G.LA.Win.Toggle()
    G.LA.Win.Render(res)
    texts = []

    def walk(el):
        for c in lua_list(el.children):
            texts.append(str(c.Label or ""))
            walk(c)
    walk(G.LA.Win.content)
    if not any("The Dark Urge keeps it" in t for t in texts):
        fails.append("F6: a tie given to The Dark Urge does not say 'The Dark Urge keeps it' in Astarion's list")
    env.counts["phrasings"] = len(TIE_SAY_WANT)
    return fails


# game widgets the F6 window steps aside for (x:Name of their XAML page): the pause menu, the message box
# (MessageBox.xaml: confirmations such as the respec warning) and its controller version
MENU_WIDGETS = [("GameMenu", "pause menu"), ("Dialog_box", "message box"), ("MessageBox_c", "controller message box")]


def check_f6_hides_under_pause_menu(env):
    """The F6 window steps aside while the game's pause menu (GameMenu widget, or a page it opens) or a message box
    (a confirmation dialog) is shown and comes back after; the UI tree is read only inside Ext.UI.Defer; the hotkey
    during the menu only changes what happens after it. Old Script Extender (no Defer): the tree is not read and the
    window is never hidden."""
    fails = []
    for widget, what in MENU_WIDGETS:
        L = client_lua(env, defer=True)
        L.execute("""
          STUB.hidden = {}
          LA.Win.SetMenuHidden = function(on) STUB.hidden[#STUB.hidden + 1] = on end
          STUB.menuProps = { Visibility = "Visible" }
          STUB.menu = STUB.mk("ls.UIWidget", WIDGET, nil, nil, STUB.menuProps)
          local layer = STUB.mk("Grid", "PauseLayer", { STUB.menu })
          STUB.contentKids[#STUB.contentKids + 1] = layer
        """.replace("WIDGET", json.dumps(widget)))
        S = run_ticks(L, 6)
        if not S.hidden or S.hidden[len(S.hidden)] is not True:
            fails.append(f"{what} shown: SetMenuHidden ended with {S.hidden[len(S.hidden)] if S.hidden else None}")
        if S.outside != 0:
            fails.append(f"{what}: {S.outside} UI tree reads outside Ext.UI.Defer")
        L.execute('STUB.menuProps.Visibility = "Collapsed"')
        S = run_ticks(L, 4, session=False)
        if S.hidden[len(S.hidden)] is not False:
            fails.append(f"{what} collapsed: the window stays hidden")
        L.execute('STUB.menuProps.Visibility = "Visible"; STUB.contentKids[#STUB.contentKids] = nil')
        S = run_ticks(L, 4, session=False)
        if S.hidden[len(S.hidden)] is not False:
            fails.append(f"{what} widget gone: the window stays hidden")
    L2 = client_lua(env, defer=False)
    L2.execute("""
      STUB.hidden = {}
      LA.Win.SetMenuHidden = function(on) STUB.hidden[#STUB.hidden + 1] = on end
      STUB.contentKids[#STUB.contentKids + 1] = STUB.mk("ls.UIWidget", "GameMenu", nil, nil, { Visibility = "Visible" })
    """)
    S2 = run_ticks(L2, 4)
    if S2.touches != 0 or any(S2.hidden[i] for i in range(1, len(S2.hidden) + 1)):
        fails.append(f"no Ext.UI.Defer: {S2.touches} UI tree reads, hidden {list(S2.hidden.values())}")
    # Window.lua: closed during the menu, reopened after; F6 during the menu flips only the reopen
    W = window_lua(env).globals().LA.Win
    W.Toggle()
    W.SetMenuHidden(True)
    if W.window.Open:
        fails.append("window still open while the pause menu is open")
    W.SetMenuHidden(False)
    if not W.window.Open:
        fails.append("window not reopened after the pause menu")
    W.SetMenuHidden(True)
    W.Toggle()
    if W.window.Open:
        fails.append("the hotkey during the pause menu opened the window over it")
    W.SetMenuHidden(False)
    if W.window.Open:
        fails.append("closed with the hotkey during the pause menu, but reopened after it")
    env.counts["scenarios"] = 3 * len(MENU_WIDGETS) + 3
    return fails


BUILD_SCREENS = [("CCLevelUpDefinition", "level-up"), ("CCRespecDefinition", "respec"),
                 ("CCFullRespecDefinition", "full respec"), ("CCCharacterDefinition", "character creation")]


def check_f6_hides_on_build_screens(env):
    """With Build Advisor loaded, the F6 window steps aside while a creation, respec or level-up screen is open (its
    component exists) and comes back after; also on Script Extender without Ext.UI.Defer, as no UI tree is read.
    Without Build Advisor the window is never hidden there."""
    fails = []
    for defer in (True, False):
        for comp, what in BUILD_SCREENS:
            for ba in (True, False):
                L = client_lua(env, defer=defer)
                L.execute("""
                  STUB.hidden = {}
                  STUB.comps = {}
                  LA.Win.SetMenuHidden = function(on) STUB.hidden[#STUB.hidden + 1] = on end
                  Ext.Mod = { IsModLoaded = function(uuid) return BA and uuid == LA.BUILD_ADVISOR_UUID end }
                  Ext.Entity.GetAllEntitiesWithComponent = function(c) return STUB.comps[c] and { {} } or {} end
                  STUB.comps[COMP] = true
                """.replace("BA and", "true and" if ba else "false and").replace("COMP", json.dumps(comp)))
                S = run_ticks(L, 4)
                last = S.hidden[len(S.hidden)] if S.hidden else None
                tag = f"{what} screen, Build Advisor {'loaded' if ba else 'not loaded'}" + ("" if defer else ", no Defer")
                if last is not ba:
                    fails.append(f"{tag}: SetMenuHidden ended with {last}")
                if ba:
                    L.execute("STUB.comps = {}")
                    S = run_ticks(L, 4, session=False)
                    if S.hidden[len(S.hidden)] is not False:
                        fails.append(f"{tag}: the window stays hidden after the screen closes")
    env.counts["scenarios"] = 2 * 2 * len(BUILD_SCREENS)
    return fails


def check_live_names(env):
    """One name per character everywhere: the name the game shows (the player's own name for the Dark Urge, sent by
    the server as res.names) in the item tooltip, the F6 window and the Sets page; the origin's name only when the
    game gives none. The server sends the party's names with every result."""
    fails = []
    names = {"darkurge": "Vex", "astarion": "Astarion"}
    tie_row = {"i": 1, "id": "SID_TIE", "n": "Stalker Gloves", "slot": "Gloves", "rank": 0, "mode": "m",
               "s": "better", "better": "darkurge", "picked": "pick", "sets": ["Set A"], "t": []}
    # tooltip: Astarion views a tie Vex keeps; Vex's own best item; no names from the game
    L = client_lua(env, defer=True)
    G = L.globals()

    def advice(res, sid):
        G.LA.Tip.Apply(L.table_from(res, recursive=True))
        return G.LA.Tip.advice[sid]
    adv = advice({"char": "astarion", "name": "Astarion", "names": names, "rows": [tie_row]}, "SID_TIE")
    body = adv.body if adv is not None else None
    if body != "Equal; Vex keeps it":
        fails.append(f"tooltip of a settled tie: {body!r}, want 'Equal; Vex keeps it'")
    own = dict(tie_row, id="SID_OWN", rank=1, s="marker", better=None, picked=None)
    adv = advice({"char": "darkurge", "name": "Vex", "names": names, "rows": [own]}, "SID_OWN")
    title = adv.title if adv is not None else ""
    if "Vex" not in str(title):
        fails.append(f"tooltip title for Vex's own item: {title!r}")
    adv = advice({"char": "astarion", "name": "Astarion", "rows": [tie_row]}, "SID_TIE")
    if (adv.body if adv is not None else None) != "Equal; The Dark Urge keeps it":
        fails.append("tooltip without names from the game: not the origin's name 'The Dark Urge'")
    # F6: the same tie in Astarion's list, and the header when Vex is selected
    for viewer, want in (("astarion", "Vex keeps it"), ("darkurge", "Vex  -  Act")):
        W = window_lua(env)
        WG = W.globals()
        res = W.table_from({"char": viewer, "name": names[viewer], "names": names, "act": 1, "build": {"n": "x"},
                            "markers": [], "roster": [], "ties": [], "rows": [tie_row]}, recursive=True)
        WG.LA.Settings.SpoilerNoticeSeen = True
        WG.LA.Win.Toggle()
        WG.LA.Win.Render(res)
        texts = []

        def walk(el):
            for c in lua_list(el.children):
                texts.append(str(c.Label or ""))
                walk(c)
        walk(WG.LA.Win.header)
        walk(WG.LA.Win.content)
        if not any(want in t for t in texts):
            fails.append(f"F6 ({viewer} selected): no {want!r}")
        if any("The Dark Urge" in t for t in texts):
            fails.append(f"F6 ({viewer} selected): still names 'The Dark Urge'")
    # Sets page: names and tie wording through the live name
    app = getattr(env, "file_overrides", {}).get("app.js") or _read(REPO, "tools", "sets_artifact", "app.js")
    if "function charName(c) { var ch = LIVE && (LIVE.chars || {})[c]; return (ch && ch.name) || CHAR_NAME[c]" not in app:
        fails.append("app.js: no charName() preferring the live game's name")
    for what, frag in (("names()", "function names(ids) { return (ids || []).map(charName)"),
                       ("tie wording", "T.say(it, lc || null, charName, "),
                       ("character rail", "<span class=\"nm\">' + esc(charName(c.id))")):
        if frag not in app:
            fails.append(f"app.js: {what} does not use the live name")
    rest = app.replace("CHAR_NAME[c.id] = c.n", "").replace("|| CHAR_NAME[c] ||", "")
    if "CHAR_NAME[" in rest:
        fails.append("app.js: a name still read straight from the origin names")
    # server: the party's names go out with the result
    main = (getattr(env, "file_overrides", {}).get("Server/Main.lua")
            or open(os.path.join(env.mods_lua, "Server", "Main.lua"), encoding="utf-8").read())
    if "res.names = names" not in main or "names[p.key] = p.name" not in main:
        fails.append("Server/Main.lua: the party's names are not sent with the result (res.names)")
    env.counts["places"] = 5
    return fails


def check_f6_filter_and_ties(env):
    """F6 window: the marker filter offers everyone / the party / the selected character, saves the choice and sends
    the selection again (the server reads the filter from it); open ties get one button per tied party member, a click
    sends the pick to the server; a tie the wearer settles has no buttons. Selected.lua sends the filter."""
    L = window_lua(env)
    G = L.globals()
    posts = []
    G.Ext.ClientNet = L.table_from({"PostMessageToServer": lambda ch, payload: posts.append((ch, payload))})
    resent = []
    G.LA.ResendSelection = lambda: resent.append(1)
    res = L.table_from({"char": "gale", "act": 1, "rows": [], "build": {"n": "x"},
                        "markers": [{"m": "a", "h": "h1", "sel": True, "who": ["Gale"]},
                                    {"m": "b", "h": "h2", "who": ["Wyll"]}],
                        "roster": [{"n": "Wyll", "camp": True, "b": "Sorlock"}],
                        "ties": [{"id": "SID_OPEN", "n": "Ring", "cands": ["gale", "karlach"]},
                                 {"id": "SID_WORN", "n": "Boots", "cands": ["gale", "wyll"], "pick": "wyll",
                                  "by": "wear"}]}, recursive=True)
    G.LA.Settings.SpoilerNoticeSeen = True
    G.LA.Win.Toggle()
    G.LA.Win.Render(res)
    fails = []

    def walk(el, out):
        for c in lua_list(el.children):
            out.append(c)
            walk(c, out)
        return out
    els = walk(G.LA.Win.header, []) + walk(G.LA.Win.content, [])
    combos = [e for e in els if e.kind == "Combo"]
    if len(combos) != 1:
        fails.append(f"{len(combos)} marker filter combos in the window")
    else:
        cb = combos[0]
        opts = lua_list(cb.Options)
        if len(opts) != 3:
            fails.append(f"the marker filter offers {len(opts)} choices, want 3 (everyone / party / selected)")
        if cb.SelectedIndex != 0:
            fails.append(f"the marker filter shows choice {cb.SelectedIndex}, the setting is 'all' (0)")
        if cb.OnChange is None:
            fails.append("the marker filter has no change handler")
        else:
            cb.SelectedIndex = 1
            cb.OnChange(cb)
            saved = json.loads(G.STUB.files[SETTINGS_FILE] or "{}")
            if G.LA.Settings.MarkerFilter != "party" or saved.get("MarkerFilter") != "party":
                fails.append(f"choosing 'party': setting {G.LA.Settings.MarkerFilter}, saved {saved.get('MarkerFilter')}")
            if not resent:
                fails.append("choosing a filter did not send the selection again")
    buttons = [e for e in els if e.kind == "Button" and "Give it to" in str(e.Label or "")]
    open_b = [b for b in buttons if "SID_OPEN" in str(b.Label)]
    worn_b = [b for b in buttons if "SID_WORN" in str(b.Label)]
    if len(open_b) != 2:
        fails.append(f"open tie: {len(open_b)} 'Give it to' buttons, want 2 (Gale, Karlach)")
    if worn_b:
        fails.append(f"a tie the wearer keeps shows {len(worn_b)} buttons")
    for btn in open_b:
        if "Karlach" in str(btn.Label) and btn.OnClick is not None:
            btn.OnClick()
    picks = [json.loads(p) for ch, p in posts if ch == G.LA.CH_PICK]
    if picks != [{"id": "SID_OPEN", "c": "karlach"}]:
        fails.append(f"clicking 'Give it to Karlach' sent {posts}")
    # Selected.lua: the filter travels with the selection and a new filter sends it again
    sel_src = _read(env.mods_lua, "Client", "Selected.lua")
    for old, new in env.lua_patches.get("Selected.lua", []):
        sel_src = sel_src.replace(old, new)
    L.execute("Ext.Entity = { GetAllEntitiesWithComponent = function() return {} end }; Ext.StaticData = {}")
    L.execute(sel_src)
    L.execute("function LA.SelectedEntity() return { Uuid = { EntityUuid = 'u-gale' } } end")
    posts.clear()
    G.LA.Settings.MarkerFilter = "selected"
    G.LA.PollSelection()
    G.LA.PollSelection()
    G.LA.Settings.MarkerFilter = "all"
    G.LA.PollSelection()
    sent = [json.loads(p).get("filter") for ch, p in posts if ch == G.LA.CH_SEL]
    if sent != ["selected", "all"]:
        fails.append(f"selection messages carried filters {sent}, want ['selected', 'all']")
    env.counts["buttons"] = len(buttons)
    return fails


def check_closest_build(env):
    """Characters on none of the builds the sets are made for get the most similar Build Advisor build, said so with
    its similarity: pure classes, odd multiclasses, an unknown subclass, no class levels, a respecced origin, weapon
    style and Build Advisor's pick as tie-breaks; the class order never changes the pick. F6 shows the closest build
    and its similarity; the item tooltip says the pick is for the closest build."""
    L = env.lua()
    G = L.globals()
    fails = []

    def ab(main):
        return {k: (17 if k == main else 10) for k in ("STR", "DEX", "CON", "INT", "WIS", "CHA")}

    def pick(key, classes, main=None, atk=None, ba_pick=None):
        ctx = {"classes": [{"name": c, "sub": s, "level": n} for c, s, n in classes]}
        if main:
            ctx["abilities"] = ab(main)
        if atk:
            ctx["atk"] = atk
        p = {"ctx": ctx}
        if key:
            p["key"] = key
        if ba_pick:
            p["baPick"] = ba_pick
        b, ck, why, c = G.LA.Logic.BuildFor(L.table_from(p, recursive=True))
        return (b.id if b is not None else None), ck, why, c

    # (case, origin key or None, classes, main ability, weapon styles, Build Advisor pick, want (origin, build id))
    rgf = [("Ranger", None, 5), ("Rogue", None, 4), ("Fighter", None, 3)]
    cases = [
        ("pure Wizard 12 (Evocation)", None, [("Wizard", "Evocation School", 12)], "INT", None, None,
         ("gale", "evoker")),
        ("pure Fighter 12 (Battle Master)", None, [("Fighter", "Battle Master", 12)], "STR", None, None,
         ("laezel", "bmgiant")),
        ("pure Barbarian 6 (Giant)", None, [("Barbarian", "Path of Giants", 6)], "STR", None, None,
         ("karlach", "giants")),
        ("Druid 12, no Druid build (Jaheira)", None, [("Druid", "Circle of the Land", 12)], "WIS", None, None,
         ("shadowheart", "lightcleric")),
        ("Monk 6 / Druid 6, no class in common", None, [("Monk", None, 6), ("Druid", None, 6)], "WIS", None, None,
         ("shadowheart", "lightcleric")),
        ("Bard 10 / Paladin 2 (CHA)", None, [("Bard", None, 10), ("Paladin", None, 2)], "CHA", None, None,
         ("laezel", "sorcadin")),
        ("Ranger 5 / Rogue 4 / Fighter 3, no subclasses: candidate order", None, rgf, "DEX", None, None,
         ("astarion", "thx")),
        ("same, Build Advisor's pick decides the tie", None, rgf, "DEX", None, "gloomassassin",
         ("astarion", "gloomassassin")),
        ("same, Assassin subclass", None,
         [("Ranger", "Gloom Stalker", 5), ("Rogue", "Assassin", 4), ("Fighter", None, 3)], "DEX", None, None,
         ("astarion", "gloomassassin")),
        ("Rogue 4 with a longbow: the archer build", None, [("Rogue", None, 4)], "DEX", ["ranged"], None,
         ("astarion", "gloomassassin")),
        ("Rogue 4 with hand crossbows", None, [("Rogue", None, 4)], "DEX", ["handxbow"], None, ("astarion", "thx")),
        ("Wizard 5, no subclass yet: the pure build", None, [("Wizard", None, 5)], "INT", None, None,
         ("gale", "evoker")),
        ("an unknown subclass (Rogue 3 'Swashbuckler')", None, [("Rogue", "Swashbuckler", 3)], "DEX", None, None,
         ("astarion", "thx")),
        ("no class levels, STR highest", None, [], "STR", None, None, ("karlach", "giants")),
        ("no class levels, nothing known: the first single-class build", None, [], None, None, None,
         ("gale", "evoker")),
        ("Astarion respecced to Wizard 12", "astarion", [("Wizard", "Evocation School", 12)], "INT", None, None,
         ("gale", "evoker")),
        ("Wyll respecced to Paladin 12 (Oathbreaker)", "wyll", [("Paladin", "Oathbreaker", 12)], "STR", None, None,
         ("darkurge", "oathbreaker")),
        ("Astarion as Rogue 3 keeps his own build", "astarion", [("Rogue", "Thief", 3)], "DEX", None, None,
         ("astarion", "thx")),
    ]
    for name, key, classes, main, atk, ba_pick, want in cases:
        got = pick(key, classes, main, atk, ba_pick)
        if (got[1], got[0]) != want:
            fails.append(f"{name}: got {got[1]}.{got[0]} ({got[2]}), want {want[0]}.{want[1]}")
            continue
        again = pick(key, list(reversed(classes)), main, atk, ba_pick)
        if again[:2] != got[:2]:
            fails.append(f"{name}: class order changes the pick ({got[1]}.{got[0]} vs {again[1]}.{again[0]})")
        own = key is not None and got[1] == key
        if own and got[3] is not None:
            fails.append(f"{name}: an origin's own build reported as the closest build")
        if not own:
            c = got[3]
            if c is None or not (0 <= c.sim <= 1) or not str(got[2]).startswith("closest build, "):
                fails.append(f"{name}: no similarity / closest-build reason ({got[2]})")

    # the record reaches the result (F6 header) and the tooltip title
    bb, _ck, why, cc = G.LA.Logic.BuildFor(L.table_from({"ctx": {"classes": [
        {"name": "Barbarian", "sub": "Path of Giants", "level": 6}]}}, recursive=True))
    state = L.table_from({"act": 1, "region": "WLD_Main_A", "paths": {}, "comp": {}, "owned": {}, "markerPos": {},
                          "ties": {}}, recursive=True)
    res = G.LA.Logic.Recommend("p_x", L.table_from({"name": "Hireling"}), state, None, None,
                               L.table_from({"build": bb, "why": why, "closest": cc}))
    if res.build is None or not res.build.closest or res.build.sim != 100 or res.build["from"] != "karlach":
        fails.append("Recommend: the result does not carry closest / similarity / whose sets "
                     f"({None if res.build is None else dict(res.build.items())})")
    elif not lua_list(res.rows):
        fails.append("Recommend for the closest build: no rows")
    else:
        G.LA.Tip.Apply(res)
        titles = [G.LA.Tip.advice[k].title for k in list(G.LA.Tip.advice.keys())]
        if not titles or not all(str(t).endswith("for Hireling (closest build)") for t in titles):
            fails.append(f"tooltip titles do not name the closest build: {titles[:2]}")
    W = window_lua(env)
    WG = W.globals()
    line = WG.LA.Win.ClosestLine(W.table_from({"build": {"n": "Path of Giants Barbarian 12", "closest": True,
                                                          "sim": 64, "from": "karlach"}}, recursive=True))
    if line != "Closest build: Path of Giants Barbarian 12 (64% alike; Karlach's sets)":
        fails.append(f"F6 closest-build line: {line!r}")
    if WG.LA.Win.ClosestLine(W.table_from({"build": {"n": "x"}}, recursive=True)) is not None:
        fails.append("F6 shows a closest-build line for a character's own build")
    env.counts["characters"] = len(cases)
    return fails


def check_gear_sets_api(env):
    """LA.Api.GearSets (what Build Advisor's Gear sections read): up to three ranked sets per build, one item list per
    act in slot order with the game's item names; 'only if you already have it' slots marked; an owned item marked
    from the last result; a build Loot Advisor has no sets for gives nil; a Tav's build is found under any origin."""
    L = env.lua()
    G = L.globals()
    fails = []
    api = G.LA.Api
    if api is None or api.GearSets is None:
        return ["LA.Api.GearSets missing"]
    n = 0
    for ck in ("astarion", "gale", "karlach", "laezel", "shadowheart", "wyll", "darkurge"):
        cd = G.LA.Data.chars[ck]
        for b in lua_list(cd.b if cd is not None else None):
            g = api.GearSets(ck, b.id)
            n += 1
            if g is None:
                fails.append(f"{ck}.{b.id}: no gear sets")
                continue
            if g.char != ck or g.build != b.n:
                fails.append(f"{ck}.{b.id}: wrong owner / name ({g.char}, {g.build})")
            ranks = sorted(g.sets.keys())
            if not ranks or ranks[0] != 1 or ranks[-1] > 3:
                fails.append(f"{ck}.{b.id}: set ranks {ranks}")
            for rank in ranks:
                for act in sorted(g.sets[rank].keys()):
                    want = b.a[act].sets[rank]
                    lst = g.sets[rank][act]
                    items = lua_list(lst["items"])
                    slots = lua_list(G.LA.SLOTS)
                    got_slots = [i.slot for i in items]
                    if got_slots != [s for s in slots if want.it[s] is not None]:
                        fails.append(f"{ck}.{b.id} set {rank} act {act}: slots {got_slots}")
                    if lst.name != want.n:
                        fails.append(f"{ck}.{b.id} set {rank} act {act}: name {lst.name!r} != {want.n!r}")
                    ow = G.LA.AsSet(want.ow)
                    for i in items:
                        if i.name != G.LA.Item(want.it[i.slot]).n:
                            fails.append(f"{ck}.{b.id} set {rank} act {act} {i.slot}: name {i.name!r}")
                        if bool(i.onlyOwned) != bool(ow[i.slot]):
                            fails.append(f"{ck}.{b.id} set {rank} act {act} {i.slot}: onlyOwned {i.onlyOwned}")
    if api.GearSets("astarion", "no_such_build") is not None:
        fails.append("a build without sets gives sets")
    tav = api.GearSets("generic", "sorcadin")
    if tav is None or tav.char != "laezel":
        fails.append(f"a Tav on sorcadin: sets of {None if tav is None else tav.char}, want laezel (first origin)")
    first = api.GearSets("astarion", "thx")
    item = first.sets[1][1]["items"][1]
    G.LA.Result = L.table_from({"rows": [{"id": item.id, "s": "owned"}]}, recursive=True)
    again = api.GearSets("astarion", "thx")
    if not again.sets[1][1]["items"][1].owned:
        fails.append("an item the last result lists as owned is not marked owned")
    if again.sets[1][1]["items"][2] is not None and again.sets[1][1]["items"][2].owned:
        fails.append("an item not owned is marked owned")
    G.LA.Result = None
    env.counts["builds"] = n
    return fails



# ============================================================ worn tied items: Osiris weapon slot names
def check_wear_slot_names(env):
    """S.Wear asks Osi.GetEquippedItem for every slot; Osiris names the weapon slots "Melee Main Weapon" etc. and finds
    nothing for "MeleeMainHand", so a tied weapon someone wears went unseen."""
    rel = os.path.join(env.mods_lua, "Server", "State.lua")
    with open(rel, encoding="utf-8") as f:
        src = f.read()
    for old, new in env.lua_patches.get("State.lua", []):
        if old not in src:
            raise RuntimeError(f"lua patch target not found in State.lua: {old[:60]!r}")
        src = src.replace(old, new)
    m = re.search(r"local EQUIP_SLOTS = \{(.*?)\}", src, re.S)
    if not m:
        return ["EQUIP_SLOTS not found in Server/State.lua"]
    slots = re.findall(r'"([^"]+)"', m.group(1))
    env.counts["slots"] = len(slots)
    need = ["Melee Main Weapon", "Melee Offhand Weapon", "Ranged Main Weapon", "Ranged Offhand Weapon", "Helmet",
            "Breast", "Cloak", "Gloves", "Boots", "Amulet", "Ring", "Ring2"]
    fails = [f"slot missing: {n}" for n in need if n not in slots]
    fails += [f"slot name Osiris does not know: {n}" for n in slots if n in ("MeleeMainHand", "MeleeOffHand",
                                                                             "RangedMainHand", "RangedOffHand")]
    return fails



def check_state_wearers(env):
    """The Sets page's live state names who wears each tied item (state.wear, from S.Wearers): party and camp, with
    or without an origin key, a party member over the camp when both wear a copy; untied items are left out.
    PageSync.BuildState writes it into the state and app.js hands it to the tie wording."""
    from lupa import LuaRuntime
    rel = os.path.join(env.mods_lua, "Server", "State.lua")
    with open(rel, encoding="utf-8") as f:
        src = f.read()
    for old, new in env.lua_patches.get("State.lua", []):
        if old not in src:
            raise RuntimeError(f"lua patch target not found in State.lua: {old[:60]!r}")
        src = src.replace(old, new)
    L = LuaRuntime(unpack_returned_tuples=True)
    L.execute("""
      LA = { try = function(f, ...) local ok, r = pcall(f, ...); if ok then return r end end,
             Data = { items = { { id = "SID_TIE", o = { "gale" }, ot = { "gale", "wyll" } },
                                { id = "SID_TIE2", o = { "karlach" }, ot = { "karlach", "wyll" } },
                                { id = "SID_TIE3", o = { "gale" }, ot = { "gale", "shadowheart" } },
                                { id = "SID_PLAIN", o = { "gale" } } } } }
      local worn = { u_vex = { Boots = "i_tie", Helmet = "i_plain" }, u_tav = { Gloves = "i_tie2" },
                     u_camp = { Boots = "i_tie_b", Amulet = "i_tie3" }, u_wyll = { Gloves = "i_tie2_b" } }
      local stat = { i_tie = "SID_TIE", i_tie_b = "SID_TIE", i_plain = "SID_PLAIN", i_tie2 = "SID_TIE2",
                     i_tie2_b = "SID_TIE2", i_tie3 = "SID_TIE3" }
      Osi = { GetEquippedItem = function(u, slot) return (worn[u] or {})[slot] end,
              GetStatString = function(i) return stat[i] end }
    """)
    L.execute(src)
    G = L.globals()
    if G.LA.State.Wearers is None:
        return ["S.Wearers missing from Server/State.lua"]
    people = L.table_from([
        {"uuid": "u_camp", "key": "gale", "name": "Gale", "inParty": False},
        {"uuid": "u_vex", "key": "darkurge", "name": "Vex", "inParty": True},
        {"uuid": "u_tav", "name": "Tav", "inParty": True},
        {"uuid": "u_wyll", "key": "wyll", "name": "Wyll", "inParty": False},
    ], recursive=True)
    got = {k: lua_dict(v) for k, v in lua_dict(G.LA.State.Wearers(people)).items()}
    want = {"SID_TIE": {"c": "darkurge", "name": "Vex"}, "SID_TIE2": {"name": "Tav"},
            "SID_TIE3": {"c": "gale", "name": "Gale"}}
    fails = [f"state.wear: {got!r}, want {want!r}"] if got != want else []
    wear = lua_dict(G.LA.State.Wear(people))
    if wear != {"SID_TIE": "darkurge"}:
        fails.append(f"S.Wear (party members with a key only): {wear!r}")
    page_sync = (getattr(env, "file_overrides", {}).get("PageSync.lua")
                 or _read(env.mods_lua, "Server", "PageSync.lua"))
    if not re.search(r"st\.wear\s*=\s*try\(S\.Wearers", page_sync):
        fails.append("PageSync.BuildState does not write state.wear from S.Wearers")
    app = getattr(env, "file_overrides", {}).get("app.js") or _read(REPO, "tools", "sets_artifact", "app.js")
    if "(LIVE.wear || {})[e.sid]" not in app:
        fails.append("app.js: tieSay does not pass the live wearer to the tie wording")
    env.counts["wearers"] = len(got)
    return fails


def check_multiplayer_and_hotkey(env):
    """Multiplayer: every player's controlled character carries ClientControl on every client; the F6 list follows the
    one of this client's player (user 1), in any order, and the F6 window does not step aside for another player's
    level-up. Build Advisor's pick is read under the character's UUID first, then under "<origin>|<name>". The hotkey
    counts only without Alt, Ctrl, Shift or the Windows key; the lock keys do not matter."""
    fails = []
    L = window_lua(env)
    G = L.globals()
    src = _read(env.mods_lua, "Client", "Selected.lua")
    for old, new in env.lua_patches.get("Selected.lua", []):
        if old not in src:
            raise RuntimeError(f"lua patch target not found in Selected.lua: {old[:60]!r}")
        src = src.replace(old, new)
    L.execute("""
      LIST, CHOICES, NAMEDBY, FRESH = {}, {}, nil, nil
      Ext.Entity = { GetAllEntitiesWithComponent = function() return LIST end }
      Ext.StaticData = { Get = function() return nil end }
      Ext.Utils = Ext.Utils or {}
      local t = 0
      Ext.Utils.MonotonicTime = function() t = t + 10000; return t end
      Ext.IO.LoadFile = function() return "ba" end
      Ext.Json.Parse = function() return { Choices = CHOICES, NamedBy = NAMEDBY, Fresh = FRESH } end
      function CHAR(uuid, name, user)
        return { Uuid = { EntityUuid = uuid }, Classes = { Classes = {} }, Origin = { Origin = "Generic" },
                 DisplayName = { Name = { Get = function() return name end } },
                 ClientCharacter = user and { ReservedUserID = user } or nil }
      end
    """)
    L.execute(src)
    picked = L.eval("function() local c = LA.DescribeSelected() return c and c.uuid, c and c.baPick end")
    for desc, lst, want in (
            ("other player first", "{ CHAR('U-THEIR', 'Tav', 2), CHAR('U-MINE', 'Tav', 1) }", "U-MINE"),
            ("own character first", "{ CHAR('U-MINE', 'Tav', 1), CHAR('U-THEIR', 'Tav', 2) }", "U-MINE"),
            ("owner unreadable", "{ CHAR('U-THEIR', 'Tav', 2), CHAR('U-X', 'Tav', nil) }", "U-X"),
            ("null user id", "{ CHAR('U-THEIR', 'Tav', 2), CHAR('U-X', 'Tav', 4294901760) }", "U-X"),
            ("only another player's", "{ CHAR('U-THEIR', 'Tav', 2), CHAR('U-THIRD', 'Tav', 3) }", None),
            ("single character, any owner", "{ CHAR('U-ONE', 'Tav', 5) }", "U-ONE")):
        L.execute("LIST = " + lst)
        got = picked()[0]
        if got != want:
            fails.append(f"selected character, {desc}: {got}, want {want}")
    L.execute("LIST = { CHAR('U-MINE', 'Tav', 1) }")
    for choices, named_by, fresh, want in (
            ("{ ['u-mine'] = 'thx', ['generic|tav'] = 'bmgiant' }", "nil", "nil", "thx"),
            ("{ ['generic|tav'] = 'bmgiant' }", "nil", "nil", "bmgiant"),
            ("{ ['generic|tav'] = 'bmgiant' }", "nil", "{ ['generic|tav'] = true }", None),
            ("{ ['u-b'] = 'bmgiant', ['generic|tav'] = 'bmgiant' }", "{ ['generic|tav'] = 'u-b' }", "nil", None)):
        L.execute(f"CHOICES = {choices}; NAMEDBY = {named_by}; FRESH = {fresh}")
        got = picked()[1]
        if got != want:
            fails.append(f"Build Advisor's pick from {choices}: {got}, want {want}")

    # the F6 window steps aside when Build Advisor shows its window, not for another player's level-up
    for mode, want in (("Party", False), ("Level Up", True)):
        C = client_lua(env, defer=True)
        C.execute("""
          STUB.hidden = {}
          LA.Win.SetMenuHidden = function(on) STUB.hidden[#STUB.hidden + 1] = on end
          Ext.Mod = { IsModLoaded = function(uuid) return uuid == LA.BUILD_ADVISOR_UUID end }
          Ext.Entity.GetAllEntitiesWithComponent = function(c) return c == "CCLevelUpDefinition" and { {} } or {} end
          Mods = { BuildAdvisor = { BA = { Current = { ctx = { mode = MODE } } } } }
        """.replace("MODE", json.dumps(mode)))
        S = run_ticks(C, 4)
        if S.hidden[len(S.hidden)] is not want:
            fails.append(f"a level-up is open somewhere, Build Advisor is in mode {mode}: F6 hidden = {not want}")

    C = client_lua(env, defer=True)
    C.execute("TOGGLES = 0; LA.Win.Toggle = function() TOGGLES = TOGGLES + 1 end")
    run_ticks(C, 1)
    press = C.eval("""function(mods, key)
      TOGGLES = 0
      LA.Settings.Hotkey = key
      STUB.handlers.KeyInput({ Event = "KeyDown", Key = key, Repeat = false, Modifiers = setmetatable({}, {
        __tostring = function() return "SDLKeyModifier(" .. mods .. ")" end }) })
      return TOGGLES
    end""")
    keys = {("F6", m): 1 for m in ("", "Num", "Caps,Num")}
    keys.update({("F6", m): 0 for m in ("LAlt", "RAlt", "LCtrl", "RCtrl", "LShift", "RShift", "LGui", "LAlt,Num")})
    # a hotkey that is a modifier key itself names that modifier in its own event
    keys.update({("RCTRL", "RCtrl,Num"): 1, ("RCTRL", "LAlt,RCtrl"): 0})
    for (key, mods), want in keys.items():
        if press(mods, key) != want:
            fails.append(f"hotkey {key} with [{mods}] toggled the window {press(mods, key)} times, want {want}")
    env.counts["key combinations"] = len(keys)
    return fails


CHECKS = [
    ("no heavy body armour for raging builds", check_no_heavy_armour_raging, False),
    ("every Builds.lua build has a profile; sync fails loudly", check_profiles_cover_builds_lua, False),
    ("class proficiencies from the game (Cleric Morningstar/Flail)", check_class_proficiencies, False),
    ("subclass names as the game shows them", check_subclass_names, False),
    ("list-only items: no frame, no tooltip text", check_list_only_no_frame_no_text, False),
    # Logic.lua ownerAvailable counts only the active party (State.lua party flag): must pass
    ("contested owners: active party only (page = F6)", check_owner_active_party_only, False),
    ("sets page sheet: subclass features under the game's subclass names", check_sheet_subclass_features, False),
    ("sets page sheet: weapon damage riders (dice and stat) counted once", check_sheet_weapon_riders, False),
    ("ranged off hand: hand crossbows only (validator + sets)", check_ranged_offhand_hand_crossbow, False),
    ("first builds follow Build Advisor; Weave kit owned by Gale", check_first_builds_and_ruled_owners, False),
    ("UI tree touched only through Ext.UI.Defer (old Script Extender: not at all)", check_noesis_only_through_defer,
     False),
    ("tooltip warnings: at most 3 lines, nothing lost, full text in F6 / page", check_tooltip_warnings, False),
    ("spoiler warning: docs, Nexus text, Sets page, handbook and once in the F6 window", check_spoiler_warning, False),
    ("builds for everyone: Tavs, hirelings, companions not loaded", check_build_for_everyone, False),
    ("marker roster: party, camp, companions who may still join; no lost ones", check_roster, False),
    ("map markers for everyone: one per spot, all names, filter, arrows for the selected", check_markers_everyone,
     False),
    ("tie picks: party only, wearer keeps it, picks survive party swaps", check_tie_picks, False),
    ("Sets page tie picks: the game's pick wins over the page's", check_page_tie_picks, False),
    ("F6 window: marker filter and tie-pick buttons", check_f6_filter_and_ties, False),
    ("meta.lsx Description: at most 250 characters, names Script Extender", check_meta_description, False),
    ("exact ties: the owner's sets get an alternative too (scorer)", check_tie_owner_alternative_scores, False),
    ("exact ties: the owner's set swaps to it when the tie goes elsewhere (F6 + Sets page)",
     check_tie_owner_alternative_swap, False),
    ("exact ties worded 'Equal for X and Y; X keeps it' (Sets page + F6)", check_tie_wording, False),
    ("F6 window hidden while the game's pause menu or a message box is open", check_f6_hides_under_pause_menu,
     False),
    ("one name per character: the game's name in tooltip, F6 and Sets page", check_live_names, False),
    ("closest build for characters on no Build Advisor build (similarity, tie-breaks, F6, tooltip)",
     check_closest_build, False),
    ("gear sets for other mods (LA.Api.GearSets: ranked sets, a list per act)", check_gear_sets_api, False),
    ("worn tied items: weapon slots asked by the names Osiris uses", check_wear_slot_names, False),
    ("F6 window hidden on the build screens when Build Advisor is loaded", check_f6_hides_on_build_screens, False),
    ("sets page sheet: body armour DEX up to the item's cap (none = no cap)", check_sheet_armour_dex_cap, False),
    ("Sets page app.js: a missing DEX cap means no cap", check_page_armour_dex_cap, False),
    ("Sets page state: who wears each tied item (party and camp, any wearer)", check_state_wearers, False),
    ("F6 in multiplayer: the own character, its pick, the own build screen; the bare hotkey",
     check_multiplayer_and_hotkey, False),
]
