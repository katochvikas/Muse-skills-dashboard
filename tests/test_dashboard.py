import contextlib, io, json, os, re, shutil, subprocess, sys, tempfile, unittest
from html.parser import HTMLParser
from unittest import mock
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
import muse_skills_dashboard as d

def make(root, folder, name="demo_skill", extra="", desc="A synthetic skill."):
    p = Path(root) / folder; p.mkdir(parents=True)
    (p / "SKILL.md").write_text("Body text must never be collected.\n")
    (p / "skill.yaml").write_text(
        f'name: {name}\ntitle: "Demo <Skill>"\ndescription: {json.dumps(desc)}\n'
        f'category: Demo\ninclude_in_prompt: true\n{extra}')
    return p

def extract_script(page):
    class ScriptParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.in_script = False
            self.parts = []
            self.found = False
        def handle_starttag(self, tag, attrs):
            if tag == "script" and not self.found:
                self.in_script = True
                self.found = True
        def handle_endtag(self, tag):
            if tag == "script" and self.in_script:
                self.in_script = False
        def handle_data(self, data):
            if self.in_script:
                self.parts.append(data)
    parser = ScriptParser()
    parser.feed(page)
    parser.close()
    script = "".join(parser.parts)
    if not parser.found or not script:
        raise AssertionError("generated page has no script element with content")
    return script

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name) / "skills"; self.root.mkdir()
    def tearDown(self): self.tmp.cleanup()
    def test_collect_evidence_and_allowlist(self):
        make(self.root, "a", extra="rationale: PRIVATE_CANARY\nskill_improvement:\n  managed: true\n  status: active\n  rationale: PRIVATE_CANARY\n")
        data = d.build_inventory([("custom", self.root)], {"demo_skill": 1767225600000})
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(data["skills"][0]["use_evidence"], "proven_last_used")
        self.assertTrue(data["skills"][0]["learned"])
        self.assertNotIn("PRIVATE_CANARY", json.dumps(data))
        self.assertNotIn("Body text", json.dumps(data))
    def test_unknown_and_retired(self):
        p = make(self.root, "a", extra="skill_improvement:\n  managed: true\n  status: retired\n")
        (p/"skill.yaml").write_text((p/"skill.yaml").read_text().replace("true\nskill", "false\nskill", 1))
        s = d.build_inventory([("custom", self.root)])["skills"][0]
        self.assertEqual((s["status"], s["use_evidence"]), ("retired", "unknown"))
    def test_xss_escaped_and_strict_page(self):
        make(self.root, "a", desc='<script>alert(1)</script><img src=x onerror=alert(2)>')
        page = d.render_html(d.build_inventory([("system", self.root)]))
        self.assertNotIn("<script>alert", page); self.assertNotIn("<img", page)
        self.assertIn("&lt;script&gt;", page); self.assertIn("default-src 'none'", page)
        self.assertNotIn(" onclick=", page); self.assertNotIn("eval(", page)
        self.assertNotIn("http://", page); self.assertNotIn("https://", page)
        self.assertIn('aria-live="polite"', page); self.assertIn("@media(max-width:460px)", page)
    def test_symlink_escape_skipped(self):
        outside = Path(self.tmp.name) / "outside"; make(outside, "evil", "evil_skill")
        try: os.symlink(outside/"evil", self.root/"linked")
        except OSError: self.skipTest("symlinks unavailable")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 0); self.assertTrue(data["errors"])
    def test_oversize_and_bad_yaml_rejected(self):
        p = make(self.root, "a"); (p/"skill.yaml").write_text("x" * (d.MAX_METADATA_BYTES + 1))
        self.assertEqual(d.build_inventory([("custom", self.root)])["totals"]["skills"], 0)
        with self.assertRaises(d.DashboardError): d.parse_skill_yaml("name: &anchor x\ntitle: T\ndescription: D\n")
        with self.assertRaises(d.DashboardError): d.parse_skill_yaml("name: ../escape\ntitle: T\ndescription: D\n")
    def test_duplicate_names(self):
        make(self.root, "a"); make(self.root, "b")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1); self.assertIn("duplicate", data["errors"][0])
    def test_recent_validation(self):
        p = Path(self.tmp.name)/"r.json"; p.write_text('{"last_used_ms":{"ok_skill":1767225600000,"bad":true,"old":1}}')
        self.assertEqual(d.load_recent(p), {"ok_skill": 1767225600000})
        p.write_text('{"last_used_ms":{},"extra":1}')
        with self.assertRaises(d.DashboardError): d.load_recent(p)
    def test_preferred_and_amendment(self):
        make(self.root, "a", extra="amends:\n  skill: base_skill\n")
        s = d.build_inventory([("custom", self.root)], preferred={"demo_skill"})["skills"][0]
        self.assertTrue(s["preferred"]); self.assertEqual(s["amends"], "base_skill")
    def test_pagination_controls_and_logic(self):
        make(self.root, "a")
        page = d.render_html(d.build_inventory([("custom", self.root)]))
        for marker in ('id="page-size"', 'data-page-action="previous"',
                       'data-page-action="next"',
                       'aria-label="Skill list pages, top"',
                       'aria-label="Skill list pages, bottom"',
                       'aria-label="Previous page of skills, top"',
                       'aria-label="Next page of skills, top"',
                       'aria-label="Previous page of skills, bottom"',
                       'aria-label="Next page of skills, bottom"',
                       "function pageState",
                       "Math.min(Math.max(1,requested),pages)",
                       "matching.slice(state.start,state.end)",
                       "function reset(){currentPage=1;apply();}"):
            self.assertIn(marker, page)
        self.assertEqual(page.count('class="pagination"'), 2)
        self.assertNotIn(" onclick=", page); self.assertNotIn("innerHTML", page)

    def tile_fixture_page(self):
        system = Path(self.tmp.name) / "system"; system.mkdir()
        custom = Path(self.tmp.name) / "custom"; custom.mkdir()
        make(system, "a", "proven_system")
        make(system, "b", "configured_system")
        unknown = make(system, "c", "unknown_system")
        (unknown/"skill.yaml").write_text((unknown/"skill.yaml").read_text().replace(
            "include_in_prompt: true", "include_in_prompt: false"))
        make(custom, "a", "proven_custom", extra=(
            "skill_improvement:\n  managed: true\n  status: active\n"
            "amends:\n  skill: proven_system\n"))
        make(custom, "b", "retired_custom", extra=(
            "skill_improvement:\n  managed: true\n  status: retired\n"))
        unknown_custom = make(custom, "c", "unknown_custom")
        (unknown_custom/"skill.yaml").write_text(
            (unknown_custom/"skill.yaml").read_text().replace(
                "include_in_prompt: true", "include_in_prompt: false"))
        data = d.build_inventory(
            [("system", system), ("custom", custom)],
            {"proven_system": 1767225600000, "proven_custom": 1767225600000})
        return d.render_html(data)
    @staticmethod
    def parse_tiles_and_cards(page):
        def attrs(text):
            return dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', text))
        tiles = [attrs(m) for m in re.findall(
            r'<button type="button" class="stat" ([^>]+)>', page)]
        cards = []
        for attr_text, name in re.findall(
                r'<article class="card" ([^>]+)><div class="card-head"><h3>[^<]*</h3>.*?</div><code>([^<]+)</code>', page):
            card = attrs(attr_text); card["name"] = name; cards.append(card)
        return tiles, cards
    @staticmethod
    def parse_breakdowns(page):
        def attrs(text):
            return dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', text))
        return [attrs(m) for m in re.findall(
            r'<button type="button" class="breakdown-button" ([^>]+)>', page)]
    def test_tile_counts_match_exact_card_sets(self):
        page = self.tile_fixture_page()
        tiles, cards = self.parse_tiles_and_cards(page)
        self.assertEqual(len(tiles), 8); self.assertEqual(len(cards), 6)
        predicates = {
            "total": lambda c: True,
            "proven_last_used": lambda c: c["data-evidence"] == "proven_last_used",
            "configured_in_prompt": lambda c: c["data-evidence"] == "configured_in_prompt",
            "unknown": lambda c: c["data-evidence"] == "unknown",
            "custom": lambda c: c["data-custom"] == "true",
            "learned": lambda c: c["data-learned"] == "true",
            "retired": lambda c: c["data-status"] == "retired",
            "amendments": lambda c: c["data-amendment"] == "true",
        }
        expected = {
            "total": 6, "proven_last_used": 2, "configured_in_prompt": 2,
            "unknown": 2, "custom": 3, "learned": 2, "retired": 1,
            "amendments": 1,
        }
        self.assertEqual([t["data-tile-filter"] for t in tiles], list(expected))
        for tile in tiles:
            key = tile["data-tile-filter"]
            with self.subTest(tile=key):
                self.assertEqual(int(tile["data-tile-count"]), expected[key])
                self.assertEqual(
                    sum(predicates[key](card) for card in cards), expected[key])
                self.assertEqual(tile["aria-pressed"],
                                 "true" if key == "total" else "false")
                self.assertIn(str(expected[key]), tile["aria-label"])
        for marker in ('id="clear-tile"', ".stat[aria-pressed=\"true\"]",
                       "Selected", "min-height:96px", ":focus-visible",
                       "Select a total to list only those skills"):
            self.assertIn(marker, page)
        self.assertNotIn(" onclick=", page); self.assertNotIn("innerHTML", page)
    def run_tile_harness(self, page, actions):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable for DOM behavior test")
        tiles, cards = self.parse_tiles_and_cards(page)
        breakdowns = self.parse_breakdowns(page)
        script = extract_script(page)
        config = {"tiles": tiles, "cards": cards, "breakdowns": breakdowns,
                  "script": script}
        harness = r"""
const vm=require('vm');const config=JSON.parse(process.argv[1]);
class El{constructor(dataset={},text=''){this.dataset=dataset;this.textContent=text;
 this.value='';this.hidden=false;this.disabled=false;this.listeners={};this.attrs={};
 this.children=[];this.options=[];this.selectedIndex=0;this.tagName='DIV';this.className='';
 this.classes=new Set();const self=this;
 this.classList={toggle:(name,force)=>{if(force)self.classes.add(name);else self.classes.delete(name);},
  contains:name=>self.classes.has(name)};}
 addEventListener(name,fn){this.listeners[name]=fn;}
 dispatch(name,event={}){this.listeners[name](event);}
 setAttribute(name,value){this.attrs[name]=value;}
 getAttribute(name){return this.attrs[name];}
 appendChild(child){this.children=this.children.filter(item=>item!==child);this.children.push(child);return child;}
 replaceChildren(...items){this.children=items;}
 focus(){global.focused=this.dataset.tileFilter||this.id;document.activeElement=this;}}
const byId={};['q','source','status','evidence','category','shown','clear-tile','skill-list','active-chips','empty-state','empty-clear']
 .forEach(id=>{byId[id]=new El();byId[id].id=id;});
byId.q.tagName='INPUT';
['source','status','evidence','category'].forEach(id=>{
 byId[id].tagName='SELECT';byId[id].dataset.label=id[0].toUpperCase()+id.slice(1);
 const values=[...new Set(config.cards.map(c=>c['data-'+id]))];
 byId[id].options=[{value:'',textContent:'All'},...values.map(v=>({value:v,textContent:v}))];});
byId['page-size']=new El();byId['page-size'].id='page-size';byId['page-size'].value='12';byId['page-size'].tagName='SELECT';
byId.sort=new El();byId.sort.id='sort';byId.sort.value='title';byId.sort.tagName='SELECT';
byId.sort.options=[['title','Title'],['name','Skill name'],['category','Category'],['source','Source'],['evidence','Evidence'],['last_newest','Last used, newest first'],['last_oldest','Last used, oldest first']]
 .map(([value,textContent])=>({value,textContent}));
Object.defineProperty(byId.sort,'selectedIndex',{get(){return this.options.findIndex(o=>o.value===this.value);}});
const tileEls=config.tiles.map(t=>{const el=new El({
 tileFilter:t['data-tile-filter'],tileLabel:t['data-tile-label'],
 tileCount:t['data-tile-count']});el.attrs['aria-pressed']=t['aria-pressed'];return el;});
const breakdownEls=config.breakdowns.map(b=>{const el=new El({
 breakdownField:b['data-breakdown-field'],breakdownValue:b['data-breakdown-value'],
 breakdownCount:b['data-breakdown-count']});el.attrs['aria-pressed']='false';return el;});
const viewEls=['cards','list'].map(view=>{const el=new El({view});el.attrs['aria-pressed']=String(view==='cards');return el;});
const cardEls=config.cards.map(c=>{const el=new El({
 name:c['data-name'],title:c['data-title'],source:c['data-source'],status:c['data-status'],
 evidence:c['data-evidence'],category:c['data-category'],custom:c['data-custom'],
 learned:c['data-learned'],amendment:c['data-amendment'],lastUsed:c['data-last-used'],
 search:c['data-search']},c.name+' '+c['data-category']);el.name=c.name;byId['skill-list'].children.push(el);return el;});
const labels=[new El(),new El()];
const pageButtons=['previous','next','previous','next'].map(a=>new El({pageAction:a}));
let keyHandler=null;
global.document={activeElement:null,getElementById:id=>byId[id],
 createElement:()=>new El(),addEventListener:(name,fn)=>{if(name==='keydown')keyHandler=fn;},
 querySelectorAll:sel=>sel==='.card'?cardEls:sel==='.page-label'?labels:
 sel==='[data-page-action]'?pageButtons:sel==='[data-breakdown-field]'?breakdownEls:
 sel==='[data-view]'?viewEls:tileEls};
const snaps={};global.focused='';
function ordered(){return byId['skill-list'].children;}
function snap(label){snaps[label]={
 visible:ordered().filter(c=>!c.hidden).map(c=>c.name),
 matching:ordered().filter(c=>c.classes.has('is-matching')).map(c=>c.name),
 pageHidden:ordered().filter(c=>c.classes.has('is-page-hidden')).map(c=>c.name),
 pressed:tileEls.filter(t=>t.attrs['aria-pressed']==='true').map(t=>t.dataset.tileFilter),
 q:byId.q.value,filters:['source','status','evidence','category'].map(id=>byId[id].value),
 page:labels[0].textContent,shown:byId.shown.textContent,
 clearHidden:byId['clear-tile'].hidden,clearText:byId['clear-tile'].textContent,
 focused:global.focused,pageSize:byId['page-size'].value,sort:byId.sort.value,
 chips:byId['active-chips'].children.map(c=>c.textContent),
 breakdownPressed:breakdownEls.filter(b=>b.attrs['aria-pressed']==='true')
  .map(b=>b.dataset.breakdownField+':'+b.dataset.breakdownValue+':'+b.dataset.breakdownCount),
 viewPressed:viewEls.filter(v=>v.attrs['aria-pressed']==='true').map(v=>v.dataset.view),
 listView:byId['skill-list'].classes.has('list-view'),
 emptyHidden:byId['empty-state'].hidden};}
function tile(key){return tileEls.find(t=>t.dataset.tileFilter===key);}
function breakdown(field,value){return breakdownEls.find(b=>b.dataset.breakdownField===field&&b.dataset.breakdownValue===value);}
function view(key){return viewEls.find(v=>v.dataset.view===key);}
function chip(index){return byId['active-chips'].children[index];}
function key(value,target){let prevented=false;keyHandler({key:value,target:target||{tagName:'BODY'},preventDefault:()=>{prevented=true;}});return prevented;}
vm.runInThisContext('(function(){'+config.script+'})()');
""" + actions + "\nconsole.log(JSON.stringify(snaps));\n"
        result = subprocess.run([node, "-e", harness, json.dumps(config)],
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)
    def test_tile_click_behavior_refinement_clear_and_pagination(self):
        snaps = self.run_tile_harness(self.tile_fixture_page(), r"""
snap('initial');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
pageButtons[1].dispatch('click');pageButtons[1].dispatch('click');snap('page3');
byId.q.value='zzz';byId.category.value='Demo';
tile('learned').dispatch('click');snap('learned');
byId.q.value='retired_custom';byId.q.dispatch('input');snap('refined');
tile('learned').dispatch('click');snap('reclicked');
tile('amendments').dispatch('click');snap('amendments');
byId['clear-tile'].dispatch('click');snap('cleared');
tile('retired').dispatch('click');snap('retired');
tile('total').dispatch('click');snap('total');
tile('custom').dispatch('click');snap('custom');
""")
        self.assertEqual(snaps["initial"]["pressed"], ["total"])
        self.assertIn("Total skills (6)", snaps["initial"]["shown"])
        self.assertEqual(snaps["page3"]["page"], "Page 3 of 3")
        learned = snaps["learned"]
        self.assertEqual(sorted(learned["visible"]),
                         ["proven_custom", "retired_custom"])
        self.assertEqual(learned["pressed"], ["learned"])
        self.assertEqual((learned["q"], learned["filters"]), ("", ["", "", "", ""]))
        self.assertEqual(learned["page"], "Page 1 of 1")
        self.assertEqual(learned["pageSize"], "2")
        self.assertIn("Learned (2)", learned["shown"])
        self.assertIn("of 2 matching skills", learned["shown"])
        self.assertFalse(learned["clearHidden"])
        self.assertEqual(learned["clearText"], "Clear Learned filter")
        self.assertEqual(snaps["refined"]["visible"], ["retired_custom"])
        self.assertEqual(snaps["refined"]["pressed"], ["learned"])
        self.assertIn("of 1 matching skills", snaps["refined"]["shown"])
        self.assertEqual(snaps["reclicked"]["pressed"], ["total"])
        self.assertEqual(snaps["reclicked"]["q"], "")
        self.assertEqual(len(snaps["reclicked"]["visible"]), 2)
        self.assertEqual(snaps["reclicked"]["page"], "Page 1 of 3")
        self.assertEqual(snaps["amendments"]["visible"], ["proven_custom"])
        self.assertEqual(snaps["cleared"]["pressed"], ["total"])
        self.assertEqual(snaps["cleared"]["focused"], "total")
        self.assertTrue(snaps["cleared"]["clearHidden"])
        self.assertEqual(snaps["retired"]["visible"], ["retired_custom"])
        self.assertEqual(snaps["total"]["pressed"], ["total"])
        self.assertEqual(len(snaps["total"]["visible"]), 2)
        self.assertEqual(sorted(snaps["custom"]["visible"]),
                         ["proven_custom", "retired_custom"])
        self.assertIn("of 3 matching skills", snaps["custom"]["shown"])
        self.assertEqual(snaps["custom"]["page"], "Page 1 of 2")
    def test_extract_script_handles_case_attributes_and_missing(self):
        self.assertEqual(
            extract_script('<SCRIPT type="text/javascript">go();</SCRIPT>'),
            "go();")
        with self.assertRaisesRegex(AssertionError, "no script element"):
            extract_script("<p>none</p>")
    def test_zero_count_tile_is_clickable_and_clears(self):
        make(self.root, "a")
        page = d.render_html(d.build_inventory([("system", self.root)]))
        snaps = self.run_tile_harness(page, r"""
tile('learned').dispatch('click');snap('zero');
tile('learned').dispatch('click');snap('back');
""")
        self.assertEqual(snaps["zero"]["visible"], [])
        self.assertEqual(snaps["zero"]["pressed"], ["learned"])
        self.assertIn("Learned (0)", snaps["zero"]["shown"])
        self.assertFalse(snaps["zero"]["clearHidden"])
        self.assertEqual(snaps["back"]["pressed"], ["total"])
        self.assertEqual(snaps["back"]["visible"], ["demo_skill"])

    def evolution_fixture_page(self):
        system = Path(self.tmp.name) / "evo-system"; system.mkdir()
        custom = Path(self.tmp.name) / "evo-custom"; custom.mkdir()
        specs = [
            (system, "a", "zebra_skill", "Zebra Café", "Travel", "Café route planning", True, ""),
            (system, "b", "alpha_skill", "Alpha Notes", "Writing", "Plain notes", True, ""),
            (custom, "a", "middle_skill", "Middle Travel", "Travel", "Route notes", False,
             "skill_improvement:\n  managed: true\n  status: retired\n"),
            (custom, "b", "beta_skill", "Beta Café", "Food", "Cafe recipes", True, ""),
        ]
        for root, folder, name, title, category, desc, prompt, extra in specs:
            path = make(root, folder, name, extra=extra, desc=desc)
            text = (path/"skill.yaml").read_text()
            text = text.replace('title: "Demo <Skill>"', f'title: {json.dumps(title)}')
            text = text.replace('category: Demo', f'category: {category}')
            if not prompt:
                text = text.replace('include_in_prompt: true', 'include_in_prompt: false')
            (path/"skill.yaml").write_text(text)
        data = d.build_inventory(
            [("system", system), ("custom", custom)],
            {"zebra_skill": 1767225600000, "alpha_skill": 1735689600000})
        data["generated_utc"] = "2026-01-03T00:00:00Z"
        data["errors"] = ["synthetic warning"]
        return d.render_html(data)
    def test_evolution_controls_security_and_freshness(self):
        page = self.evolution_fixture_page()
        for marker in ('id="sort"', 'value="last_newest"', 'value="last_oldest"',
                       'id="active-chips"', 'data-breakdown-field="category"',
                       'data-breakdown-field="source"', 'data-breakdown-field="status"',
                       'data-breakdown-field="evidence"', '<meter ',
                       'data-view="cards"', 'data-view="list"',
                       'Snapshot generated 2026-01-03T00:00:00Z',
                       '1 collection warning', 'href="#warnings"',
                       '<details><summary>How use is labelled</summary>',
                       '2 days before snapshot', '>Retired</span>',
                       'class="skip-link"', 'min-height:44px',
                       'prefers-reduced-motion:reduce', '@media print',
                       '.card.is-matching{display:block!important;',
                       'Press slash to focus search'):
            self.assertIn(marker, page)
        for forbidden in (' onclick=', ' style=', 'innerHTML', 'eval(',
                          'localStorage', 'sessionStorage', 'fetch(',
                          'XMLHttpRequest', 'http://', 'https://'):
            self.assertNotIn(forbidden, page)
        breakdowns = self.parse_breakdowns(page)
        travel = [b for b in breakdowns if b["data-breakdown-field"] == "category"
                  and b["data-breakdown-value"] == "Travel"]
        self.assertEqual(travel[0]["data-breakdown-count"], "2")
        self.assertIn("2 skills", travel[0]["aria-label"])
    def test_evolution_sort_search_breakdown_view_keyboard_and_print(self):
        snaps = self.run_tile_harness(self.evolution_fixture_page(), r"""
snap('initial');
byId.sort.value='last_newest';byId.sort.dispatch('change');snap('newest');
byId.sort.value='last_oldest';byId.sort.dispatch('change');snap('oldest');
byId.sort.value='name';byId.sort.dispatch('change');snap('name');
byId.q.value='cafe route';byId.q.dispatch('input');snap('tokens');
chip(0).dispatch('click');snap('chipRemoved');
byId.q.value='zzz';byId.category.value='Food';tile('custom').dispatch('click');
breakdown('category','Travel').dispatch('click');snap('breakdown');
byId['page-size'].value='1';byId['page-size'].dispatch('change');
pageButtons[1].dispatch('click');snap('page2');
view('list').dispatch('click');snap('list');
key('/');snap('slash');
key('/',byId.q);snap('slashTyping');
byId.q.value='cafe';byId.q.dispatch('input');snap('search');
key('Escape',byId.q);snap('escapeSearch');
key('Escape');snap('escapeClear');
byId.q.value='no match';byId.q.dispatch('input');snap('empty');
byId['empty-clear'].dispatch('click');snap('emptyCleared');
""")
        self.assertEqual(snaps["initial"]["visible"],
                         ["alpha_skill", "beta_skill", "middle_skill", "zebra_skill"])
        self.assertEqual(snaps["newest"]["visible"],
                         ["zebra_skill", "alpha_skill", "beta_skill", "middle_skill"])
        self.assertEqual(snaps["oldest"]["visible"],
                         ["alpha_skill", "zebra_skill", "beta_skill", "middle_skill"])
        self.assertEqual(snaps["name"]["visible"],
                         ["alpha_skill", "beta_skill", "middle_skill", "zebra_skill"])
        self.assertEqual(snaps["tokens"]["visible"], ["zebra_skill"])
        self.assertEqual(snaps["tokens"]["chips"],
                         ["Search: cafe route ×", "Clear all filters"])
        self.assertEqual(len(snaps["chipRemoved"]["visible"]), 4)
        self.assertEqual(snaps["chipRemoved"]["chips"], [])
        breakdown = snaps["breakdown"]
        self.assertEqual(breakdown["visible"], ["middle_skill", "zebra_skill"])
        self.assertEqual(breakdown["matching"], breakdown["visible"])
        self.assertEqual(breakdown["pressed"], ["total"])
        self.assertEqual((breakdown["q"], breakdown["filters"]),
                         ("", ["", "", "", "Travel"]))
        self.assertEqual(breakdown["breakdownPressed"], ["category:Travel:2"])
        self.assertIn("of 2 matching skills", breakdown["shown"])
        self.assertEqual(snaps["page2"]["page"], "Page 2 of 2")
        self.assertEqual(snaps["page2"]["matching"],
                         ["middle_skill", "zebra_skill"])
        self.assertEqual(snaps["page2"]["pageHidden"], ["middle_skill"])
        self.assertEqual(snaps["list"]["page"], "Page 2 of 2")
        self.assertEqual(snaps["list"]["viewPressed"], ["list"])
        self.assertTrue(snaps["list"]["listView"])
        self.assertEqual(snaps["slash"]["focused"], "q")
        self.assertEqual(snaps["search"]["visible"], ["zebra_skill"])
        self.assertEqual(snaps["escapeSearch"]["q"], "")
        self.assertEqual(snaps["escapeSearch"]["filters"], ["", "", "", "Travel"])
        self.assertEqual(snaps["escapeClear"]["filters"], ["", "", "", ""])
        self.assertEqual(snaps["escapeClear"]["sort"], "name")
        self.assertEqual(snaps["escapeClear"]["viewPressed"], ["list"])
        self.assertFalse(snaps["empty"]["emptyHidden"])
        self.assertEqual(snaps["emptyCleared"]["q"], "")
        self.assertEqual(len(snaps["emptyCleared"]["visible"]), 1)
        self.assertEqual(snaps["emptyCleared"]["pageSize"], "1")
    def test_chips_remove_each_refinement_and_clear_all_preserves_view_sort(self):
        snaps = self.run_tile_harness(self.evolution_fixture_page(), r"""
byId.sort.value='category';byId.sort.dispatch('change');
view('list').dispatch('click');
tile('custom').dispatch('click');
byId.q.value='cafe';byId.q.dispatch('input');
byId.category.value='Food';byId.category.dispatch('change');snap('all');
chip(0).dispatch('click');snap('tileRemoved');
chip(0).dispatch('click');snap('searchRemoved');
chip(1).dispatch('click');snap('cleared');
""")
        self.assertEqual(snaps["all"]["chips"], [
            "Tile: Custom ×", "Search: cafe ×", "Category: Food ×",
            "Clear all filters"])
        self.assertEqual(snaps["tileRemoved"]["pressed"], ["total"])
        self.assertEqual(snaps["tileRemoved"]["q"], "cafe")
        self.assertEqual(snaps["searchRemoved"]["q"], "")
        self.assertEqual(snaps["searchRemoved"]["filters"], ["", "", "", "Food"])
        self.assertEqual(snaps["cleared"]["filters"], ["", "", "", ""])
        self.assertEqual(snaps["cleared"]["sort"], "category")
        self.assertEqual(snaps["cleared"]["viewPressed"], ["list"])
        self.assertEqual(snaps["cleared"]["chips"], [])


    def test_roots_are_required_not_built_in(self):
        with self.assertRaises(SystemExit) as caught:
            d.main([])
        self.assertEqual(caught.exception.code, 2)
    def test_readme_install_prompt(self):
        readme = (Path(__file__).parents[1]/"README.md").read_text()
        self.assertEqual(readme.count("https://github.com/"), 1)
        for phrase in ("inspect and vet the repository", "run its tests",
                       "read only", "Invent no usage", "dedicated",
                       "search, filters, pagination, clickable total tiles, sorting",
                       "breakdowns, active filter chips, cards or compact list view",
                       "CodeQL", "every code change",
                       "private and unpublished",
                       "no credentials", "no network calls",
                       "before any external write or publication"):
            self.assertIn(phrase, readme)
    def test_release_workflow_runs_on_every_main_push(self):
        root = Path(__file__).parents[1]
        workflow = (root/".github/workflows/release.yml").read_text()
        for marker in ("push:", "- main", "contents: write",
                       "python3 -W error -m unittest",
                       "gh release create", '--target "$GITHUB_SHA"',
                       "--generate-notes", "persist-credentials: false"):
            self.assertIn(marker, workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("Every push to `main`", (root/"README.md").read_text())
    def run_main(self, args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return d.main(args)
    def test_identical_resolved_outputs_rejected(self):
        make(self.root, "a")
        out = Path(self.tmp.name) / "same.out"; out.write_text("keep\n")
        code = self.run_main(["--root", f"custom={self.root}",
                              "--json-output", str(out),
                              "--html-output", str(Path(self.tmp.name) / "sub" / ".." / "same.out")])
        self.assertEqual(code, 2); self.assertEqual(out.read_text(), "keep\n")
    def test_outputs_must_not_overwrite_json_inputs(self):
        make(self.root, "a")
        recent = Path(self.tmp.name) / "recent.json"
        recent.write_text('{"last_used_ms":{}}\n')
        preferred = Path(self.tmp.name) / "preferred.json"
        preferred.write_text('{"preferred":[]}\n')
        safe = Path(self.tmp.name) / "safe.out"
        cases = [
            ("--recent-skills", recent, "--json-output", recent, "--html-output", safe),
            ("--recent-skills", recent, "--json-output", safe, "--html-output", recent),
            ("--preferred", preferred, "--json-output", preferred, "--html-output", safe),
            ("--preferred", preferred, "--json-output", safe, "--html-output", preferred),
        ]
        for input_flag, input_path, json_flag, json_out, html_flag, html_out in cases:
            with self.subTest(input_flag=input_flag, json_out=json_out, html_out=html_out):
                before = input_path.read_text()
                code = self.run_main(["--root", f"custom={self.root}",
                                      input_flag, str(input_path),
                                      json_flag, str(json_out),
                                      html_flag, str(html_out)])
                self.assertEqual(code, 2)
                self.assertEqual(input_path.read_text(), before)
                self.assertFalse(safe.exists())
    def test_outputs_inside_skill_root_rejected(self):
        make(self.root, "a")
        safe = Path(self.tmp.name) / "safe.out"
        for json_out, html_out in [(self.root / "out.json", safe),
                                   (safe, self.root / "nested" / "out.html")]:
            with self.subTest(json_out=json_out, html_out=html_out):
                code = self.run_main(["--root", f"custom={self.root}",
                                      "--json-output", str(json_out),
                                      "--html-output", str(html_out)])
                self.assertEqual(code, 2)
                self.assertFalse(json_out.exists()); self.assertFalse(html_out.exists())
                self.assertFalse(safe.exists())
    def test_both_outputs_rendered_before_either_is_written(self):
        make(self.root, "a")
        json_out = Path(self.tmp.name) / "out.json"
        html_out = Path(self.tmp.name) / "out.html"
        json_out.write_text("keep json\n"); html_out.write_text("keep html\n")
        with mock.patch.object(d, "render_html", side_effect=d.DashboardError("render failed")):
            code = self.run_main(["--root", f"custom={self.root}",
                                  "--json-output", str(json_out),
                                  "--html-output", str(html_out)])
        self.assertEqual(code, 2)
        self.assertEqual(json_out.read_text(), "keep json\n")
        self.assertEqual(html_out.read_text(), "keep html\n")
    def test_scanning_continues_after_warning_cap(self):
        for i in range(105):
            (self.root / f"bad{i:03d}").mkdir()
        make(self.root, "zzz_valid")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(len(data["errors"]), d.MAX_ERRORS)
        self.assertEqual(data["errors"].count(d.TRUNCATION_WARNING), 1)
        self.assertIn("truncated", data["errors"][-1])
    def test_duplicate_warnings_capped_with_truncation(self):
        for i in range(105):
            make(self.root, f"dup{i:03d}")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(len(data["errors"]), d.MAX_ERRORS)
        self.assertEqual(data["errors"].count(d.TRUNCATION_WARNING), 1)
    def test_deeply_nested_json_inputs_are_dashboard_errors(self):
        p = Path(self.tmp.name) / "nested.json"
        p.write_text("[" * 10000 + "]" * 10000)
        with self.assertRaises(d.DashboardError): d.load_recent(p)
        with self.assertRaises(d.DashboardError): d.load_preferred(p)
    def test_missing_root_is_clear_error(self):
        with self.assertRaises(d.DashboardError): d.collect_root("custom", self.root/"missing")
if __name__ == "__main__": unittest.main()
