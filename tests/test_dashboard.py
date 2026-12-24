import contextlib, html as html_lib, io, json, os, re, shutil, subprocess, sys, tempfile, time, unittest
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
        self.assertIn('aria-live="polite"', page); self.assertIn("@media(max-width:599px)", page)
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
                r'<article class="card" ([^>]+)><div class="table-cell skill-cell" data-label="Skill"><div class="card-head"><h3>[^<]*</h3>.*?</div><code>([^<]+)</code>', page):
            card = attrs(attr_text); card["name"] = name; cards.append(card)
        return tiles, cards
    @staticmethod
    def parse_breakdowns(page):
        def attrs(text):
            return dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', text))
        return [attrs(m) for m in re.findall(
            r'<button type="button" class="breakdown-button" ([^>]+)>', page)]
    @staticmethod
    def parse_presets(page):
        def attrs(text):
            return dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', text))
        return [attrs(m) for m in re.findall(
            r'<button type="button" class="preset-button" ([^>]+)>', page)]
    @staticmethod
    def parse_state_buttons(page, class_name):
        def attrs(text):
            return dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', text))
        return [attrs(m) for m in re.findall(
            rf'<button type="button" class="{class_name}" ([^>]+)>', page)]
    @staticmethod
    def parse_select_options(page, select_id):
        match = re.search(
            rf'<select id="{select_id}"[^>]*>(.*?)</select>', page, re.S)
        if not match:
            return []
        options = []
        for attr_text, text in re.findall(r'<option ([^>]*)>([^<]*)</option>', match.group(1)):
            attrs = dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', attr_text))
            options.append({"value": html_lib.unescape(attrs.get("value", "")),
                            "label": html_lib.unescape(attrs.get("data-label", text)),
                            "text": html_lib.unescape(text)})
        return options
    @staticmethod
    def parse_buttons(page, class_name):
        result = []
        for attr_text, text in re.findall(
                rf'<button type="button" class="{class_name}" ([^>]*)>([^<]*)</button>', page):
            attrs = dict(re.findall(r'([a-z][a-z0-9-]*)="([^"]*)"', attr_text))
            attrs["text"] = html_lib.unescape(text)
            result.append(attrs)
        return result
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
    def run_tile_harness(self, page, actions, fixed_now_ms=None):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable for DOM behavior test")
        tiles, cards = self.parse_tiles_and_cards(page)
        breakdowns = self.parse_breakdowns(page)
        presets = self.parse_presets(page)
        selects = {select_id: self.parse_select_options(page, select_id)
                   for select_id in ("source", "status", "evidence", "category", "flag", "recency")}
        details = self.parse_buttons(page, "details-button")
        amendments = self.parse_buttons(page, "amendment-jump")
        quality = self.parse_state_buttons(page, "quality-button")
        overlap = self.parse_state_buttons(page, "overlap-button")
        compare = self.parse_buttons(page, "compare-button")
        script = extract_script(page)
        snapshot_match = re.search(r'data-generated-utc="([^"]*)"', page)
        config = {"tiles": tiles, "cards": cards, "breakdowns": breakdowns, "presets": presets,
                  "snapshotGenerated": snapshot_match.group(1) if snapshot_match else "",
                  "fixedNow": fixed_now_ms,
                  "selects": selects, "details": details, "quality": quality,
                  "overlap": overlap, "compare": compare,
                  "amendments": amendments, "script": script}
        harness = r"""
const vm=require('vm');const config=JSON.parse(require('fs').readFileSync(0,'utf8'));
class El{constructor(dataset={},text=''){this.dataset=dataset;this.textContent=text;
 this.value='';this.hidden=false;this.disabled=false;this.listeners={};this.attrs={};
 this.children=[];this.options=[];this.selectedIndex=0;this.tagName='DIV';this.className='';
 this.classes=new Set();const self=this;
 this.classList={toggle:(name,force)=>{if(force)self.classes.add(name);else self.classes.delete(name);},
  contains:name=>self.classes.has(name)};}
 addEventListener(name,fn){this.listeners[name]=fn;}
 dispatch(name,event={}){return this.listeners[name](event);}
 setAttribute(name,value){this.attrs[name]=value;if(name==='open')this.open=true;}
 getAttribute(name){return this.attrs[name];}
 hasAttribute(name){return name in this.attrs;}
 removeAttribute(name){delete this.attrs[name];if(name==='open')this.open=false;}
 showModal(){this.open=true;this.attrs.open='';}
 close(){this.open=false;delete this.attrs.open;if(this.listeners.close)this.listeners.close({});}
 appendChild(child){this.children=this.children.filter(item=>item!==child);this.children.push(child);return child;}
 replaceChildren(...items){this.children=items;}
 focus(){global.focused=this.focusLabel||this.dataset.tileFilter||this.id||this.dataset.name||this.className;document.activeElement=this;}}
const byId={};['q','source','status','evidence','category','flag','recency','shown','clear-tile','skill-list','active-chips','empty-state','empty-clear','detail-dialog','detail-close','detail-amendment-jump','detail-title','detail-name','detail-description','detail-source','detail-status','detail-category','detail-evidence','detail-prompt','detail-learned','detail-custom','detail-preferred','detail-amends','detail-last-used','detail-relative-age','detail-copy-name','detail-copy-status','detail-related-summary','detail-related-list','empty-message','empty-clear-search','toolbar-status','command-open','command-dialog','command-input','command-list','command-count','command-more','command-close','search-help','help-dialog','help-close','overview','breakdowns','presets','data-quality','overlap','skills','compare-tray','compare-status','compare-selected','compare-open','compare-clear','compare-dialog','compare-close','compare-table-body','compare-head-a','compare-head-b','table-head']
 .forEach(id=>{byId[id]=new El();byId[id].id=id;});
byId.q.tagName='INPUT';byId['detail-copy-name'].focusLabel='detail-copy-name';byId['detail-dialog'].hidden=true;byId['detail-dialog'].open=false;byId['detail-amendment-jump'].hidden=true;byId['help-dialog'].hidden=true;byId['help-dialog'].open=false;byId['empty-clear-search'].hidden=true;byId['search-help'].focusLabel='search-help';byId['help-close'].focusLabel='help-close';byId['command-open'].focusLabel='command-open';byId['command-input'].tagName='INPUT';byId['command-input'].focusLabel='command-input';byId['command-dialog'].hidden=true;byId['command-dialog'].open=false;byId['command-more'].hidden=true;byId['compare-tray'].hidden=true;byId['compare-dialog'].hidden=true;byId['compare-dialog'].open=false;byId['compare-open'].focusLabel='compare-open';byId['compare-clear'].focusLabel='compare-clear';byId['compare-close'].focusLabel='compare-close';['overview','breakdowns','presets','data-quality','overlap','skills'].forEach(id=>{byId[id].focusLabel='section:'+id;byId[id].scrollIntoView=()=>{};});
['source','status','evidence','category','flag','recency'].forEach(id=>{
 byId[id].tagName='SELECT';
 byId[id].dataset.label={source:'Source',status:'Status',evidence:'Evidence',category:'Category',flag:'Flag',recency:'Timestamp age'}[id];
 byId[id].options=config.selects[id].map(o=>({value:o.value,textContent:o.text,dataset:{label:o.label}}));
 Object.defineProperty(byId[id],'selectedIndex',{get(){return this.options.findIndex(o=>o.value===this.value);}});});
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
const presetEls=config.presets.map(b=>{const el=new El({
 preset:b['data-preset'],presetLabel:b['data-preset-label'],
 presetCount:b['data-preset-count']});el.attrs['aria-pressed']='false';return el;});
function stateDataset(b,prefix){const dataset={};Object.entries(b).forEach(([key,value])=>{
 if(key.startsWith('data-state-')){const part=key.slice(11);
  dataset['state'+part[0].toUpperCase()+part.slice(1)]=value;}});
 dataset[prefix]=b['data-'+prefix];dataset[prefix+'Label']=b['data-'+prefix+'-label'];
 dataset[prefix+'Count']=b['data-'+prefix+'-count'];return dataset;}
const qualityEls=config.quality.map(b=>{const el=new El(stateDataset(b,'quality'));
 el.attrs['aria-pressed']='false';el.focusLabel='quality:'+b['data-quality'];return el;});
const overlapEls=config.overlap.map(b=>{const el=new El(stateDataset(b,'overlap'));
 el.attrs['aria-pressed']='false';el.focusLabel='overlap:'+b['data-overlap'];return el;});
const compareEls=config.compare.map(b=>{const el=new El({name:b['data-name']},b.text);
 el.className='compare-button';el.attrs['aria-pressed']='false';
 el.focusLabel='compare:'+b['data-name'];return el;});
const viewEls=['cards','list','minimal','table'].map(view=>{const el=new El({view});el.attrs['aria-pressed']=String(view==='cards');el.focusLabel='view:'+view;return el;});
const groupEls=['none','category','source','evidence','status'].map(group=>{const el=new El({group});el.className='group-button';el.attrs['aria-pressed']=String(group==='none');el.focusLabel='group:'+group;return el;});
const fieldEls=['description','tags','last-used'].map(fieldToggle=>{const el=new El({fieldToggle});el.tagName='INPUT';el.checked=true;el.focusLabel='field:'+fieldToggle;return el;});
const themeEls=['system','light','dark'].map(themeChoice=>{const el=new El({themeChoice});el.attrs['aria-pressed']=String(themeChoice==='system');el.focusLabel='theme:'+themeChoice;return el;});
const cardEls=config.cards.map(c=>{const el=new El({
 name:c['data-name'],title:c['data-title'],source:c['data-source'],status:c['data-status'],
 evidence:c['data-evidence'],category:c['data-category'],custom:c['data-custom'],
 learned:c['data-learned'],amendment:c['data-amendment'],lastUsed:c['data-last-used'],
 description:c['data-description'],prompt:c['data-prompt'],preferred:c['data-preferred'],
 amends:c['data-amends'],amendsTargetExists:c['data-amends-target-exists'],
 recency:c['data-recency'],relativeAge:c['data-relative-age'],search:c['data-search']},c.name+' '+c['data-category']);el.name=c.name;el.focusLabel='card:'+c.name;byId['skill-list'].children.push(el);return el;});
const labels=[new El(),new El()];
const detailEls=config.details.map(b=>{const el=new El({name:b['data-name']},b.text);el.className='details-button';el.focusLabel='details:'+b['data-name'];return el;});
const amendmentEls=config.amendments.map(b=>{const el=new El({target:b['data-target']},b.text);el.className='amendment-jump';el.focusLabel='amendment:'+b['data-target'];return el;});
const pageButtons=['first','previous','next','last','first','previous','next','last'].map(a=>new El({pageAction:a}));
let keyHandler=null;let clipboardText='';let clipboardFail=false;
Object.defineProperty(globalThis,'navigator',{configurable:true,value:{clipboard:{writeText:async text=>{
 if(clipboardFail)throw new Error('denied');clipboardText=text;}}}});
global.document={activeElement:null,documentElement:{dataset:{theme:'system'},attrs:{'data-theme':'system'},setAttribute(name,value){this.attrs[name]=value;}},getElementById:id=>byId[id],
 createElement:()=>new El(),addEventListener:(name,fn)=>{if(name==='keydown')keyHandler=fn;},
 querySelectorAll:sel=>sel==='.card'?cardEls:sel==='.page-label'?labels:
 sel==='[data-page-action]'?pageButtons:sel==='[data-breakdown-field]'?breakdownEls:
 sel==='[data-preset]'?presetEls:sel==='[data-quality]'?qualityEls:sel==='[data-overlap]'?overlapEls:sel==='.compare-button'?compareEls:sel==='[data-field-toggle]'?fieldEls:sel==='[data-view]'?viewEls:sel==='[data-group]'?groupEls:sel==='[data-theme-choice]'?themeEls:sel==='.details-button'?detailEls:sel==='.card .amendment-jump'?amendmentEls:sel==='.table-cell'?[]:tileEls};
const snaps={};global.focused='';
function ordered(){return byId['skill-list'].children.filter(c=>cardEls.includes(c));}
function snap(label){snaps[label]={
 visible:ordered().filter(c=>!c.hidden).map(c=>c.name),
 matching:ordered().filter(c=>c.classes.has('is-matching')).map(c=>c.name),
 pageHidden:ordered().filter(c=>c.classes.has('is-page-hidden')).map(c=>c.name),
 pressed:tileEls.filter(t=>t.attrs['aria-pressed']==='true').map(t=>t.dataset.tileFilter),
 q:byId.q.value,filters:['source','status','evidence','category','flag','recency'].map(id=>byId[id].value),
 options:Object.fromEntries(['source','status','evidence','category','flag','recency'].map(id=>[id,byId[id].options.map(o=>o.value+':'+o.textContent)])),
 page:labels[0].textContent,shown:byId.shown.textContent,
 clearHidden:byId['clear-tile'].hidden,clearText:byId['clear-tile'].textContent,
 focused:global.focused,pageSize:byId['page-size'].value,sort:byId.sort.value,
 chips:byId['active-chips'].children.map(c=>c.textContent),
 presetPressed:presetEls.filter(b=>b.attrs['aria-pressed']==='true')
  .map(b=>b.dataset.preset+':'+b.dataset.presetCount),
 qualityPressed:qualityEls.filter(b=>b.attrs['aria-pressed']==='true')
  .map(b=>b.dataset.quality+':'+b.dataset.qualityCount),
 overlapPressed:overlapEls.filter(b=>b.attrs['aria-pressed']==='true')
  .map(b=>b.dataset.overlap+':'+b.dataset.overlapCount),
 compare:{selected:compareEls.filter(b=>b.attrs['aria-pressed']==='true').map(b=>b.dataset.name),
  labels:compareEls.map(b=>b.dataset.name+':'+b.textContent+':'+(b.attrs['aria-label']||'')),
  trayHidden:byId['compare-tray'].hidden,status:byId['compare-status'].textContent,
  names:byId['compare-selected'].children.map(item=>item.textContent),
  removes:byId['compare-selected'].children.map(item=>item.children[0]?item.children[0].dataset.name:''),
  openDisabled:byId['compare-open'].disabled,
  dialogOpen:byId['compare-dialog'].open,dialogHidden:byId['compare-dialog'].hidden,
  headA:byId['compare-head-a'].textContent,headB:byId['compare-head-b'].textContent,
  rows:byId['compare-table-body'].children.map(row=>row.children.map(cell=>cell.textContent))},
 copyStatus:byId['detail-copy-status'].textContent,clipboardText:clipboardText,
 breakdownPressed:breakdownEls.filter(b=>b.attrs['aria-pressed']==='true')
  .map(b=>b.dataset.breakdownField+':'+b.dataset.breakdownValue+':'+b.dataset.breakdownCount),
 viewPressed:viewEls.filter(v=>v.attrs['aria-pressed']==='true').map(v=>v.dataset.view),
 groupPressed:groupEls.filter(v=>v.attrs['aria-pressed']==='true').map(v=>v.dataset.group),
 sequence:byId['skill-list'].children.map(c=>cardEls.includes(c)?'card:'+c.name:c.className+':'+c.textContent),
 screenHeadings:byId['skill-list'].children.filter(c=>c.className==='group-heading').map(c=>c.textContent),
 printHeadings:byId['skill-list'].children.filter(c=>c.className==='group-print-heading').map(c=>c.textContent),
 listView:byId['skill-list'].classes.has('list-view'),
 minimalView:byId['skill-list'].classes.has('minimal-view'),
 tableView:byId['skill-list'].classes.has('table-view'),
 tableHeadHidden:byId['table-head'].hidden,
 tableHeadFirst:byId['skill-list'].children[0]===byId['table-head'],
 listRole:byId['skill-list'].attrs.role||'',
 cardRoles:cardEls.map(c=>c.attrs.role||''),
 toolbarStatus:byId['toolbar-status'].textContent,
 theme:document.documentElement.dataset.theme,
 themeAttr:document.documentElement.attrs['data-theme'],
 themePressed:themeEls.filter(v=>v.attrs['aria-pressed']==='true').map(v=>v.dataset.themeChoice),
 command:{open:byId['command-dialog'].open,hidden:byId['command-dialog'].hidden,
  input:byId['command-input'].value,count:byId['command-count'].textContent,
  actions:byId['command-list'].children.map(b=>b.textContent),
  moreHidden:byId['command-more'].hidden,more:byId['command-more'].textContent},
 fields:{checked:fieldEls.map(v=>v.checked),
  hideDescription:byId['skill-list'].classes.has('hide-description'),
  hideTags:byId['skill-list'].classes.has('hide-tags'),
  hideLastUsed:byId['skill-list'].classes.has('hide-last-used')},
 emptyHidden:byId['empty-state'].hidden,
 emptyMessage:byId['empty-message'].textContent,
 emptyClearSearchHidden:byId['empty-clear-search'].hidden,
 help:{open:byId['help-dialog'].open,hidden:byId['help-dialog'].hidden},
 pageDisabled:pageButtons.map(b=>b.disabled),
 highlighted:ordered().filter(c=>c.classes.has('is-highlight')).map(c=>c.name),
 dialog:{open:byId['detail-dialog'].open,hidden:byId['detail-dialog'].hidden,
  title:byId['detail-title'].textContent,name:byId['detail-name'].textContent,
  description:byId['detail-description'].textContent,source:byId['detail-source'].textContent,
  status:byId['detail-status'].textContent,category:byId['detail-category'].textContent,
  evidence:byId['detail-evidence'].textContent,prompt:byId['detail-prompt'].textContent,
  learned:byId['detail-learned'].textContent,custom:byId['detail-custom'].textContent,
  preferred:byId['detail-preferred'].textContent,amends:byId['detail-amends'].textContent,
  lastUsed:byId['detail-last-used'].textContent,relativeAge:byId['detail-relative-age'].textContent,
  jumpHidden:byId['detail-amendment-jump'].hidden,jumpTarget:byId['detail-amendment-jump'].dataset.target||'',
  relatedSummary:byId['detail-related-summary'].textContent,
  related:byId['detail-related-list'].children.map(b=>({name:b.dataset.name||'',text:b.textContent,label:b.attrs['aria-label']||'',className:b.className}))}};}
function tile(key){return tileEls.find(t=>t.dataset.tileFilter===key);}
function preset(key){return presetEls.find(b=>b.dataset.preset===key);}
function quality(key){return qualityEls.find(b=>b.dataset.quality===key);}
function overlap(key){return overlapEls.find(b=>b.dataset.overlap===key);}
function compare(name){return compareEls.find(b=>b.dataset.name===name);}
function compareRemove(name){return byId['compare-selected'].children
 .map(item=>item.children[0]).find(b=>b&&b.dataset.name===name);}
function setClipboardFail(value){clipboardFail=value;}
function breakdown(field,value){return breakdownEls.find(b=>b.dataset.breakdownField===field&&b.dataset.breakdownValue===value);}
function view(key){return viewEls.find(v=>v.dataset.view===key);}
function group(key){return groupEls.find(v=>v.dataset.group===key);}
function theme(key){return themeEls.find(v=>v.dataset.themeChoice===key);}
function field(key){return fieldEls.find(v=>v.dataset.fieldToggle===key);}
function commandAction(text){return byId['command-list'].children.find(b=>b.textContent.includes(text));}
function setCommand(value){byId['command-input'].value=value;byId['command-input'].dispatch('input');}
function chip(index){return byId['active-chips'].children[index];}
function key(value,target,mods={}){let prevented=false;keyHandler({key:value,target:target||{tagName:'BODY'},preventDefault:()=>{prevented=true;},...mods});return prevented;}
function details(name){return detailEls.find(b=>b.dataset.name===name);}
function related(name){return byId['detail-related-list'].children.find(b=>b.dataset.name===name);}
function amendment(target){return amendmentEls.find(b=>b.dataset.target===target);}
if(config.fixedNow!==null&&config.fixedNow!==undefined){const OriginalDate=Date;
 global.Date=class extends OriginalDate{constructor(...args){super(...(args.length?args:[config.fixedNow]));}
  static now(){return config.fixedNow;}};}
vm.runInThisContext('(function(){'+config.script+'})()');
""" + "(async()=>{" + actions + "\nconsole.log(JSON.stringify(snaps));})();\n"
        env = dict(os.environ); env["TZ"] = "America/Los_Angeles"
        result = subprocess.run([node, "-e", harness], input=json.dumps(config),
                                text=True, capture_output=True, timeout=30, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)
    def test_tile_click_behavior_refinement_clear_and_pagination(self):
        snaps = self.run_tile_harness(self.tile_fixture_page(), r"""
snap('initial');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
pageButtons[2].dispatch('click');pageButtons[2].dispatch('click');snap('page3');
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
        self.assertEqual((learned["q"], learned["filters"]), ("", ["", "", "", "", "", ""]))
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
                       'data-view="cards"', 'data-view="list"', 'data-view="minimal"',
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
pageButtons[2].dispatch('click');snap('page2');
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
                         ("", ["", "", "", "Travel", "", ""]))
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
        self.assertEqual(snaps["escapeSearch"]["filters"], ["", "", "", "Travel", "", ""])
        self.assertEqual(snaps["escapeClear"]["filters"], ["", "", "", "", "", ""])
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
        self.assertEqual(snaps["searchRemoved"]["filters"], ["", "", "", "Food", "", ""])
        self.assertEqual(snaps["cleared"]["filters"], ["", "", "", "", "", ""])
        self.assertEqual(snaps["cleared"]["sort"], "category")
        self.assertEqual(snaps["cleared"]["viewPressed"], ["list"])
        self.assertEqual(snaps["cleared"]["chips"], [])


    def test_slice1_toolbar_density_theme_help_and_empty_recovery(self):
        page = self.evolution_fixture_page()
        for marker in ('class="results-toolbar"', 'position:sticky',
                       'id="toolbar-status"', 'id="command-open"',
                       'href="#overview"', 'href="#breakdowns"',
                       'href="#presets"', 'href="#skills"',
                       '>Cards</button>', '>Compact</button>', '>Minimal</button>',
                       'data-theme-choice="system"', 'data-theme-choice="light"',
                       'data-theme-choice="dark"', 'data-theme="system"',
                       '--focus:', '--selected:', 'forced-colors:active',
                       'font-variant-numeric:tabular-nums', 'scroll-margin-top:',
                       'id="search-help"', 'id="help-dialog"', '<kbd>?</kbd>',
                       'class="card-description"', 'tag tag-evidence',
                       '.grid.minimal-view .card-description',
                       '.grid.minimal-view .tag:not(.tag-evidence)',
                       '@media print', '.results-toolbar,.pagination',
                       '.grid.minimal-view .card-description,.grid.minimal-view .card-details,.grid.hide-description .card-description,.grid.hide-last-used .card-last-used{display:block!important}',
                       'id="empty-message"', 'id="empty-clear-search"',
                       '>Clear search</button>', '>Clear all filters</button>'):
            self.assertIn(marker, page)
        for forbidden in ('localStorage', 'sessionStorage', 'history.pushState',
                          'location.hash', 'fetch(', 'XMLHttpRequest'):
            self.assertNotIn(forbidden, page)
        snaps = self.run_tile_harness(page, r"""
snap('initial');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
pageButtons[2].dispatch('click');snap('page2');
view('minimal').dispatch('click');snap('minimal');
view('list').dispatch('click');snap('compact');
theme('dark').dispatch('click');snap('dark');
theme('light').dispatch('click');snap('light');
theme('system').dispatch('click');snap('system');
byId['command-open'].dispatch('click');snap('commandOpen');key('Escape');snap('commandEscape');
byId['search-help'].dispatch('click');snap('helpButton');
key('Escape');snap('helpEscape');
key('?',{tagName:'BODY',focus(){global.focused='body';}});snap('helpQuestion');
byId['help-close'].dispatch('click');snap('helpClosed');
byId.q.value='no match';byId.q.dispatch('input');snap('emptySearch');
byId['empty-clear-search'].dispatch('click');snap('emptySearchCleared');
byId.category.value='Food';byId.category.dispatch('change');
byId.q.value='zzz';byId.q.dispatch('input');snap('emptyMixed');
byId['empty-clear'].dispatch('click');snap('emptyAllCleared');
tile('retired').dispatch('click');byId.q.value='alpha';byId.q.dispatch('input');snap('emptyTileSearch');
""")
        self.assertEqual(snaps["initial"]["toolbarStatus"], snaps["initial"]["shown"])
        self.assertEqual(snaps["page2"]["page"], "Page 2 of 2")
        self.assertEqual(snaps["minimal"]["page"], "Page 2 of 2")
        self.assertEqual(snaps["minimal"]["visible"], snaps["page2"]["visible"])
        self.assertEqual(snaps["minimal"]["matching"], snaps["page2"]["matching"])
        self.assertEqual(snaps["minimal"]["viewPressed"], ["minimal"])
        self.assertTrue(snaps["minimal"]["minimalView"])
        self.assertFalse(snaps["minimal"]["listView"])
        self.assertEqual(snaps["compact"]["viewPressed"], ["list"])
        self.assertTrue(snaps["compact"]["listView"])
        self.assertFalse(snaps["compact"]["minimalView"])
        for key in ("dark", "light", "system"):
            self.assertEqual(snaps[key]["theme"], key)
            self.assertEqual(snaps[key]["themeAttr"], key)
            self.assertEqual(snaps[key]["themePressed"], [key])
            self.assertEqual(snaps[key]["visible"], snaps["compact"]["visible"])
        self.assertTrue(snaps["commandOpen"]["command"]["open"])
        self.assertEqual(snaps["commandOpen"]["focused"], "command-input")
        self.assertFalse(snaps["commandEscape"]["command"]["open"])
        self.assertEqual(snaps["commandEscape"]["focused"], "command-open")
        self.assertTrue(snaps["helpButton"]["help"]["open"])
        self.assertEqual(snaps["helpButton"]["focused"], "help-close")
        self.assertFalse(snaps["helpEscape"]["help"]["open"])
        self.assertEqual(snaps["helpEscape"]["focused"], "search-help")
        self.assertTrue(snaps["helpQuestion"]["help"]["open"])
        self.assertFalse(snaps["helpClosed"]["help"]["open"])
        self.assertEqual(snaps["helpClosed"]["focused"], "search-help")
        self.assertIn("Active cause: Search: no match", snaps["emptySearch"]["emptyMessage"])
        self.assertFalse(snaps["emptySearch"]["emptyClearSearchHidden"])
        self.assertEqual(snaps["emptySearchCleared"]["q"], "")
        self.assertEqual(snaps["emptySearchCleared"]["focused"], "q")
        self.assertIn("Search: zzz", snaps["emptyMixed"]["emptyMessage"])
        self.assertIn("Category: Food", snaps["emptyMixed"]["emptyMessage"])
        self.assertEqual(snaps["emptyAllCleared"]["q"], "")
        self.assertEqual(snaps["emptyAllCleared"]["filters"], ["", "", "", "", "", ""])
        self.assertIn("Tile: Retired", snaps["emptyTileSearch"]["emptyMessage"])
        self.assertIn("Search: alpha", snaps["emptyTileSearch"]["emptyMessage"])

    def test_slice2_command_menu_and_fields(self):
        page = self.evolution_fixture_page()
        for marker in ('id="command-open"', '>Command menu</button>',
                       'aria-keyshortcuts="Control+K Meta+K"',
                       'id="command-dialog"', 'id="command-input"',
                       'id="command-list"', 'id="command-count"',
                       'id="command-more"', '<summary>Fields</summary>',
                       'data-field-toggle="description"',
                       'data-field-toggle="tags"',
                       'data-field-toggle="last-used"',
                       'Details always stays visible',
                       'class="muted card-last-used"',
                       '.grid.hide-description .card-description',
                       '.grid.hide-tags .tags',
                       '.grid.hide-last-used .card-last-used',
                       '.grid.hide-tags .tags{display:flex!important}',
                       'Control K', 'Command K'):
            self.assertIn(marker, page)
        for forbidden in ('quick-jump', 'Quick jump', 'localStorage',
                          'sessionStorage', 'history.pushState',
                          'location.hash', 'innerHTML'):
            self.assertNotIn(forbidden, page)
        snaps = self.run_tile_harness(page, r"""
byId.sort.value='name';byId.sort.dispatch('change');
view('minimal').dispatch('click');theme('dark').dispatch('click');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
tile('custom').dispatch('click');byId.q.value='cafe';byId.q.dispatch('input');
byId['command-open'].dispatch('click');snap('open');
setCommand('Alpha Notes');snap('skillFilter');
byId['command-input'].dispatch('keydown',{key:'Enter',preventDefault(){}});snap('skillJump');
byId.q.focus();key('k',byId.q,{ctrlKey:true});snap('ctrlK');
key('Escape',byId['command-input']);snap('escapeToSearch');
key('k',byId.q,{metaKey:true,altKey:true});snap('altGuard');
key('k',byId.q,{ctrlKey:true,metaKey:true});snap('bothGuard');
key('K',byId.q,{metaKey:true});snap('metaK');
setCommand('jump to skill:');snap('skillCount');
setCommand('theme');snap('themeCount');
setCommand('zzz');snap('zeroCount');
setCommand('theme light');
byId['command-input'].dispatch('keydown',{key:'Enter',preventDefault(){}});snap('themeEnter');
byId['command-open'].dispatch('click');setCommand('show tile learned');
commandAction('Show tile: Learned').dispatch('click');snap('tileAction');
byId['command-open'].dispatch('click');setCommand('custom and learned');snap('presetFilter');
commandAction('Show preset: Custom and Learned').dispatch('click');snap('presetAction');
byId['command-open'].dispatch('click');setCommand('density compact');
commandAction('Set density: Compact').dispatch('click');snap('viewAction');
byId['command-open'].dispatch('click');setCommand('go to section breakdowns');
commandAction('Go to section: Breakdowns').dispatch('click');snap('sectionAction');
byId['command-open'].dispatch('click');setCommand('shortcuts');
commandAction('Open search help').dispatch('click');snap('helpAction');
key('Escape');snap('helpEscape');
byId['command-open'].dispatch('click');setCommand('clear all');
commandAction('Clear all filters').dispatch('click');snap('clearAction');
field('description').checked=false;field('description').dispatch('change');
field('tags').checked=false;field('tags').dispatch('change');
field('last-used').checked=false;field('last-used').dispatch('change');snap('fieldsOff');
field('tags').checked=true;field('tags').dispatch('change');snap('fieldsPartial');
""")
        self.assertTrue(snaps["open"]["command"]["open"])
        self.assertEqual(snaps["open"]["focused"], "command-input")
        self.assertEqual(snaps["open"]["command"]["count"],
                         "37 matching actions. Showing 12.")
        self.assertEqual(len(snaps["open"]["command"]["actions"]), 12)
        self.assertFalse(snaps["open"]["command"]["moreHidden"])
        self.assertEqual(snaps["open"]["command"]["more"],
                         "25 more actions. Keep typing to narrow.")
        self.assertEqual(snaps["skillFilter"]["command"]["count"],
                         "1 matching actions. Showing 1.")
        self.assertEqual(snaps["skillFilter"]["command"]["actions"],
                         ["Jump to skill: Alpha Notes (alpha_skill)"])
        jump = snaps["skillJump"]
        self.assertFalse(jump["command"]["open"])
        self.assertEqual(jump["pressed"], ["total"])
        self.assertEqual((jump["q"], jump["filters"]),
                         ("", ["", "", "", "", "", ""]))
        self.assertEqual(jump["sort"], "name")
        self.assertEqual(jump["viewPressed"], ["minimal"])
        self.assertEqual(jump["theme"], "dark")
        self.assertEqual(jump["pageSize"], "2")
        self.assertEqual(jump["focused"], "card:alpha_skill")
        self.assertEqual(jump["highlighted"], ["alpha_skill"])
        self.assertTrue(snaps["ctrlK"]["command"]["open"])
        self.assertFalse(snaps["escapeToSearch"]["command"]["open"])
        self.assertEqual(snaps["escapeToSearch"]["focused"], "q")
        self.assertFalse(snaps["altGuard"]["command"]["open"])
        self.assertFalse(snaps["bothGuard"]["command"]["open"])
        self.assertTrue(snaps["metaK"]["command"]["open"])
        self.assertEqual(snaps["skillCount"]["command"]["count"],
                         "4 matching actions. Showing 4.")
        self.assertEqual(snaps["themeCount"]["command"]["count"],
                         "3 matching actions. Showing 3.")
        self.assertEqual(snaps["zeroCount"]["command"]["count"],
                         "0 matching actions. Showing 0.")
        self.assertEqual(snaps["zeroCount"]["command"]["actions"], [])
        self.assertEqual(snaps["themeEnter"]["theme"], "light")
        self.assertEqual(snaps["themeEnter"]["focused"], "theme:light")
        self.assertEqual(snaps["tileAction"]["pressed"], ["learned"])
        self.assertEqual(snaps["tileAction"]["matching"], ["middle_skill"])
        self.assertEqual(snaps["presetFilter"]["command"]["count"],
                         "1 matching actions. Showing 1.")
        self.assertEqual(snaps["presetAction"]["matching"], ["middle_skill"])
        self.assertEqual(snaps["presetAction"]["presetPressed"],
                         ["custom_learned:1"])
        self.assertEqual(snaps["viewAction"]["viewPressed"], ["list"])
        self.assertEqual(snaps["sectionAction"]["focused"], "section:breakdowns")
        self.assertTrue(snaps["helpAction"]["help"]["open"])
        self.assertFalse(snaps["helpAction"]["command"]["open"])
        self.assertFalse(snaps["helpEscape"]["help"]["open"])
        self.assertEqual(snaps["helpEscape"]["focused"], "command-open")
        self.assertEqual(snaps["clearAction"]["pressed"], ["total"])
        self.assertEqual(snaps["clearAction"]["focused"], "q")
        self.assertEqual(snaps["fieldsOff"]["fields"], {
            "checked": [False, False, False], "hideDescription": True,
            "hideTags": True, "hideLastUsed": True})
        self.assertEqual(snaps["fieldsOff"]["visible"],
                         snaps["clearAction"]["visible"])
        self.assertEqual(snaps["fieldsPartial"]["fields"]["checked"],
                         [False, True, False])
        self.assertFalse(snaps["fieldsPartial"]["fields"]["hideTags"])

    def inspect_fixture_data(self, preferred_known=True):
        def skill(name, title, source="system", status="installed",
                  category="Demo", prompt=True, learned=False, preferred=False,
                  amends=None, last_used=None, evidence=None):
            if evidence is None:
                evidence = ("proven_last_used" if last_used else
                            "configured_in_prompt" if prompt else "unknown")
            return {
                "name": name, "title": title,
                "description": f"Synthetic {title} description.",
                "category": category, "source": source, "status": status,
                "include_in_prompt": prompt, "learned": learned,
                "custom": source == "custom",
                "preferred": preferred if preferred_known else None,
                "amends": amends, "last_used_utc": last_used,
                "use_evidence": evidence,
            }
        skills = [
            skill("base_skill", "Base", last_used="2025-12-02T00:00:00Z"),
            skill("learned_custom", "Learned Custom", source="custom",
                  learned=True, preferred=True, amends="base_skill",
                  last_used="2025-11-01T00:00:00Z"),
            skill("missing_amendment", "Missing Amendment", source="custom",
                  learned=True, amends="ghost_skill", prompt=False),
            skill("retired_skill", "Retired", source="custom", status="retired",
                  learned=True, last_used="2025-07-04T00:00:00Z"),
            skill("old_skill", "Old", category="Archive",
                  last_used="2025-07-03T00:00:00Z"),
            skill("future_skill", "Future", category="Archive",
                  last_used="2026-01-02T00:00:00Z"),
            skill("unknown_skill", "Unknown", prompt=False),
        ]
        totals = {
            "skills": len(skills),
            "by_source": {"custom": 3, "system": 4},
            "by_status": {"installed": 6, "retired": 1},
            "by_use_evidence": {"configured_in_prompt": 1,
                                "proven_last_used": 5, "unknown": 1},
            "by_category": {"Archive": 2, "Demo": 5},
            "learned": 3, "custom": 3, "amendments": 2,
            "preferred_known": preferred_known,
        }
        return {"schema_version": 1, "generated_utc": "2026-01-01T00:00:00Z",
                "totals": totals, "evidence_notes": ["Synthetic evidence note."],
                "skills": skills, "errors": []}
    def test_recency_boundaries_and_preferred_known_unknown(self):
        generated = "2026-01-01T00:00:00Z"
        cases = {
            "2025-12-02T00:00:00Z": "within_30",
            "2025-12-01T00:00:00Z": "days_31_90",
            "2025-10-03T00:00:00Z": "days_31_90",
            "2025-10-02T00:00:00Z": "days_91_180",
            "2025-07-05T00:00:00Z": "days_91_180",
            "2025-07-04T00:00:00Z": "over_180",
            None: "none",
            "2026-01-02T00:00:00Z": "future",
        }
        for last_used, expected in cases.items():
            with self.subTest(last_used=last_used):
                self.assertEqual(d._recency_bucket(generated, last_used), expected)
        known = d.render_html(self.inspect_fixture_data(True))
        unknown = d.render_html(self.inspect_fixture_data(False))
        self.assertIn('value="preferred" data-label="Preferred"', known)
        self.assertNotIn('value="preferred"', unknown)
        self.assertIn("Not recorded in supplied data", unknown)
        for marker in ('id="flag"', 'id="recency"', 'id="detail-dialog"',
                       'class="details-button"', 'data-recency="within_30"',
                       'data-recency="over_180"', 'data-recency="future"',
                       'target not in inventory',
                       'data-page-action="first"', 'data-page-action="last"',
                       'Breakdown counts are global snapshot counts',
                       'Timestamp age uses the snapshot time',
                       'not activity or frequency'):
            self.assertIn(marker, known)
        self.assertEqual(known.count('data-page-action="first"'), 2)
        self.assertEqual(known.count('data-page-action="last"'), 2)
        self.assertEqual(len(self.parse_buttons(known, "details-button")), 7)
        self.assertEqual(
            [b["data-target"] for b in self.parse_buttons(known, "amendment-jump") if "data-target" in b],
            ["base_skill"])
        for forbidden in (' onclick=', ' style=', 'innerHTML', 'eval(',
                          'localStorage', 'sessionStorage', 'fetch(',
                          'XMLHttpRequest', 'http://', 'https://'):
            self.assertNotIn(forbidden, known)
    def test_flag_recency_facets_dialog_jump_and_page_keys(self):
        page = d.render_html(self.inspect_fixture_data(True))
        snaps = self.run_tile_harness(page, r"""
snap('initial');
byId.flag.value='learned';byId.flag.dispatch('change');snap('learned');
byId.recency.value='days_31_90';byId.recency.dispatch('change');snap('learnedRecent');
tile('custom').dispatch('click');snap('tileClears');
byId.flag.value='amendment_target_missing';byId.flag.dispatch('change');snap('missing');
byId.flag.value='preferred';byId.flag.dispatch('change');snap('preferred');
byId.flag.value='configured_in_prompt';byId.flag.dispatch('change');snap('configured');
tile('total').dispatch('click');
byId.recency.value='within_30';byId.recency.dispatch('change');snap('within');
byId.recency.value='over_180';byId.recency.dispatch('change');snap('over');
byId.recency.value='none';byId.recency.dispatch('change');snap('none');
byId.recency.value='future';byId.recency.dispatch('change');snap('future');
byId.recency.value='';byId.recency.dispatch('change');
byId.q.value='learned_custom';byId.q.dispatch('input');
byId.category.value='Demo';byId.category.dispatch('change');snap('facets');
chip(1).dispatch('click');snap('chipFocus');
details('learned_custom').dispatch('click');snap('dialog');
key('Escape');snap('dialogEscape');
details('missing_amendment').dispatch('click');snap('missingDialog');
byId['detail-close'].dispatch('click');snap('dialogClosed');
byId['page-size'].value='1';byId['page-size'].dispatch('change');
byId.sort.value='name';byId.sort.dispatch('change');
amendment('base_skill').dispatch('click');snap('jump');
pageButtons[3].dispatch('click');snap('last');
key('p');snap('pKey');
key('n');snap('nKey');
key('n',byId.q);snap('nTyping');
key('n',null,{ctrlKey:true});snap('nModifier');
pageButtons[0].dispatch('click');snap('first');
key('/',null,{metaKey:true});snap('slashModifier');
""")
        self.assertIn("learned:Learned (3)", snaps["initial"]["options"]["flag"])
        self.assertIn("preferred:Preferred (1)", snaps["initial"]["options"]["flag"])
        self.assertIn("within_30:Within 30 days of snapshot (1)", snaps["initial"]["options"]["recency"])
        self.assertIn("proven_last_used:Proven last used (5)",
                      snaps["initial"]["options"]["evidence"])
        self.assertEqual(sorted(snaps["learned"]["visible"]),
                         ["learned_custom", "missing_amendment", "retired_skill"])
        self.assertEqual(snaps["learnedRecent"]["visible"], ["learned_custom"])
        self.assertEqual(snaps["tileClears"]["filters"], ["", "", "", "", "", ""])
        self.assertEqual(sorted(snaps["tileClears"]["visible"]),
                         ["learned_custom", "missing_amendment", "retired_skill"])
        self.assertEqual(snaps["missing"]["visible"], ["missing_amendment"])
        self.assertEqual(snaps["preferred"]["visible"], ["learned_custom"])
        self.assertEqual(sorted(snaps["configured"]["matching"]), ["learned_custom", "retired_skill"])
        self.assertNotIn("missing_amendment", snaps["configured"]["matching"])
        self.assertEqual(snaps["within"]["visible"], ["base_skill"])
        self.assertEqual(sorted(snaps["over"]["visible"]),
                         ["old_skill", "retired_skill"])
        self.assertEqual(sorted(snaps["none"]["visible"]),
                         ["missing_amendment", "unknown_skill"])
        self.assertEqual(snaps["future"]["visible"], ["future_skill"])
        self.assertEqual(snaps["facets"]["visible"], ["learned_custom"])
        self.assertIn("custom:Custom (1)", snaps["facets"]["options"]["source"])
        self.assertIn("system:System (0)", snaps["facets"]["options"]["source"])
        self.assertIn("Archive:Archive (0)", snaps["facets"]["options"]["category"])
        self.assertIn("Demo:Demo (1)", snaps["facets"]["options"]["category"])
        self.assertIn("learned:Learned (1)", snaps["facets"]["options"]["flag"])
        self.assertIn("within_30:Within 30 days of snapshot (0)",
                      snaps["facets"]["options"]["recency"])
        self.assertEqual(snaps["chipFocus"]["focused"], "category")
        dialog = snaps["dialog"]["dialog"]
        self.assertTrue(dialog["open"])
        self.assertEqual(dialog["title"], "Learned Custom")
        self.assertEqual(dialog["name"], "learned_custom")
        self.assertEqual(dialog["preferred"], "Yes")
        self.assertEqual(dialog["amends"], "base_skill")
        self.assertFalse(dialog["jumpHidden"])
        self.assertEqual(dialog["jumpTarget"], "base_skill")
        self.assertEqual(snaps["dialog"]["focused"], "detail-close")
        self.assertFalse(snaps["dialogEscape"]["dialog"]["open"])
        self.assertEqual(snaps["dialogEscape"]["focused"], "details:learned_custom")
        self.assertEqual(snaps["dialogEscape"]["q"], "learned_custom")
        missing_dialog = snaps["missingDialog"]["dialog"]
        self.assertIn("target not in inventory", missing_dialog["amends"])
        self.assertTrue(missing_dialog["jumpHidden"])
        self.assertEqual(snaps["dialogClosed"]["focused"],
                         "details:missing_amendment")
        self.assertEqual(snaps["jump"]["visible"], ["base_skill"])
        self.assertEqual(snaps["jump"]["page"], "Page 1 of 7")
        self.assertEqual(snaps["jump"]["focused"], "card:base_skill")
        self.assertEqual(snaps["jump"]["highlighted"], ["base_skill"])
        self.assertEqual(snaps["jump"]["q"], "")
        self.assertEqual(snaps["jump"]["filters"], ["", "", "", "", "", ""])
        self.assertEqual(snaps["last"]["page"], "Page 7 of 7")
        self.assertEqual(snaps["last"]["pageDisabled"],
                         [False, False, True, True, False, False, True, True])
        self.assertEqual(snaps["pKey"]["page"], "Page 6 of 7")
        self.assertEqual(snaps["nKey"]["page"], "Page 7 of 7")
        self.assertEqual(snaps["nTyping"]["page"], "Page 7 of 7")
        self.assertEqual(snaps["nModifier"]["page"], "Page 7 of 7")
        self.assertEqual(snaps["first"]["page"], "Page 1 of 7")
        self.assertEqual(snaps["first"]["pageDisabled"],
                         [True, True, False, False, True, True, False, False])
        self.assertNotEqual(snaps["slashModifier"]["focused"], "q")


    def test_insight_presets_exact_pressed_manual_change_and_zero(self):
        page = d.render_html(self.inspect_fixture_data(True))
        presets = self.parse_presets(page)
        self.assertEqual(
            [(p["data-preset"], p["data-preset-label"], int(p["data-preset-count"]))
             for p in presets],
            [("custom_learned", "Custom and Learned", 3),
             ("retired_configured", "Retired and Configured in prompt", 1),
             ("installed_unknown", "Installed and Use unknown", 2),
             ("learned_unknown", "Learned and Use unknown", 1),
             ("amendment_target_missing", "Amendment target missing", 1)])
        snaps = self.run_tile_harness(page, r"""
byId.sort.value='name';byId.sort.dispatch('change');
view('list').dispatch('click');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
pageButtons[2].dispatch('click');
preset('custom_learned').dispatch('click');snap('customLearned');
byId.q.value='missing';byId.q.dispatch('input');snap('manualSearch');
byId.q.value='';byId.q.dispatch('input');snap('restored');
byId.flag.value='custom';byId.flag.dispatch('change');snap('manualFlag');
preset('retired_configured').dispatch('click');snap('retiredConfigured');
preset('installed_unknown').dispatch('click');snap('installedUnknown');
preset('learned_unknown').dispatch('click');snap('learnedUnknown');
preset('amendment_target_missing').dispatch('click');snap('missingTarget');
""")
        self.assertEqual(snaps["customLearned"]["matching"],
                         ["learned_custom", "missing_amendment", "retired_skill"])
        self.assertEqual(snaps["customLearned"]["visible"],
                         ["learned_custom", "missing_amendment"])
        self.assertEqual(snaps["customLearned"]["page"], "Page 1 of 2")
        self.assertEqual(snaps["customLearned"]["presetPressed"], ["custom_learned:3"])
        self.assertEqual(snaps["customLearned"]["chips"],
                         ["Tile: Custom ×", "Flag: Learned ×", "Clear all filters"])
        self.assertIn("Preset: Custom and Learned (3).", snaps["customLearned"]["shown"])
        self.assertEqual((snaps["customLearned"]["sort"], snaps["customLearned"]["pageSize"]),
                         ("name", "2"))
        self.assertEqual(snaps["customLearned"]["viewPressed"], ["list"])
        self.assertEqual(snaps["manualSearch"]["presetPressed"], [])
        self.assertEqual(snaps["restored"]["presetPressed"], ["custom_learned:3"])
        self.assertEqual(snaps["manualFlag"]["presetPressed"], [])
        self.assertEqual(snaps["retiredConfigured"]["matching"], ["retired_skill"])
        self.assertEqual(snaps["retiredConfigured"]["presetPressed"],
                         ["retired_configured:1"])
        self.assertEqual(sorted(snaps["installedUnknown"]["matching"]),
                         ["missing_amendment", "unknown_skill"])
        self.assertEqual(snaps["installedUnknown"]["presetPressed"],
                         ["installed_unknown:2"])
        self.assertEqual(snaps["learnedUnknown"]["matching"], ["missing_amendment"])
        self.assertEqual(snaps["missingTarget"]["matching"], ["missing_amendment"])
        zero = self.run_tile_harness(self.evolution_fixture_page(), r"""
preset('retired_configured').dispatch('click');snap('zero');
byId['empty-clear'].dispatch('click');snap('cleared');
""")
        self.assertEqual(zero["zero"]["matching"], [])
        self.assertEqual(zero["zero"]["presetPressed"], ["retired_configured:0"])
        self.assertFalse(zero["zero"]["emptyHidden"])
        self.assertIn("Preset: Retired and Configured in prompt (0).", zero["zero"]["shown"])
        self.assertEqual(len(zero["cleared"]["matching"]), 4)
        self.assertEqual(zero["cleared"]["presetPressed"], [])
    def test_structured_search_qualifiers_fallback_and_plain(self):
        data = self.inspect_fixture_data(True)
        data["skills"][-1]["description"] += " foo:bar"
        data["skills"][0]["category"] = "Work and knowledge"
        data["skills"][0]["use_evidence"] = "configured_in_prompt"
        snaps = self.run_tile_harness(d.render_html(data), r"""
const queries=[
 ['category','category:arc'],['categoryPartial','category:know'],
 ['source','source:custom'],['status','status:retired'],
 ['evidenceProven','evidence:proven'],['evidenceConfigured','evidence:configured'],
 ['evidenceUnknown','evidence:unknown'],['name','name:learned'],
 ['amends','amends:ghost'],['isLearned','is:learned'],
 ['isCustom','is:custom'],['isRetired','is:retired'],
 ['isAmendment','is:amendment'],['isConfigured','is:configured'],
 ['isPreferred','is:preferred'],['unknownField','foo:bar'],
 ['unknownIs','is:banana'],['plain','synthetic learned']];
for(const [label,query] of queries){
 byId.q.value=query;byId.q.dispatch('input');snap(label);}
""")
        expected = {
            "category": ["future_skill", "old_skill"],
            "categoryPartial": ["base_skill"],
            "source": ["learned_custom", "missing_amendment", "retired_skill"],
            "status": ["retired_skill"],
            "evidenceProven": ["future_skill", "learned_custom",
                               "old_skill", "retired_skill"],
            "evidenceConfigured": ["base_skill"],
            "evidenceUnknown": ["missing_amendment", "unknown_skill"],
            "name": ["learned_custom"],
            "amends": ["missing_amendment"],
            "isLearned": ["learned_custom", "missing_amendment", "retired_skill"],
            "isCustom": ["learned_custom", "missing_amendment", "retired_skill"],
            "isRetired": ["retired_skill"],
            "isAmendment": ["learned_custom", "missing_amendment"],
            "isConfigured": ["base_skill", "future_skill", "learned_custom",
                             "old_skill", "retired_skill"],
            "isPreferred": ["learned_custom"],
            "unknownField": ["unknown_skill"],
            "unknownIs": [],
            "plain": ["learned_custom", "missing_amendment", "retired_skill"],
        }
        for label, names in expected.items():
            with self.subTest(query=label):
                self.assertEqual(sorted(snaps[label]["matching"]), sorted(names))
        unknown_preferred = self.run_tile_harness(
            d.render_html(self.inspect_fixture_data(False)), r"""
byId.q.value='is:preferred';byId.q.dispatch('input');snap('preferred');
""")
        self.assertEqual(unknown_preferred["preferred"]["matching"], [])
    def test_data_quality_overlap_and_compare_two_skills(self):
        page = self.tile_fixture_page()
        quality = {b["data-quality"]: int(b["data-quality-count"])
                   for b in self.parse_state_buttons(page, "quality-button")}
        self.assertEqual(quality, {
            "amendment_target_missing": 0, "timestamp_after_snapshot": 0,
            "use_unknown": 2, "retired_configured": 1})
        for marker in ('data-quality-item="warnings" data-quality-label="Collection warnings" data-quality-count="0"',
                       'data-quality-item="preferred_not_recorded"',
                       'data-quality-count="6"', "No skill filter",
                       "Overlaps are not additive", "Do not add these counts together",
                       'id="compare-tray"', 'id="compare-dialog"',
                       "No score or recommendation", ".compare-tray",
                       "@media(max-width:599px){.compare-table",
                       ".quality-panel,.overlap-wrap,.compare-tray"):
            self.assertIn(marker, page)
        overlap = {b["data-overlap"]: int(b["data-overlap-count"])
                   for b in self.parse_state_buttons(page, "overlap-button")}
        self.assertEqual(overlap["evidence_source_proven_last_used_system"], 1)
        self.assertEqual(overlap["evidence_source_proven_last_used_custom"], 1)
        self.assertEqual(overlap["evidence_source_configured_in_prompt_custom"], 1)
        self.assertEqual(overlap["evidence_source_unknown_system"], 1)
        self.assertEqual(overlap["evidence_status_configured_in_prompt_retired"], 1)
        self.assertEqual(overlap["evidence_status_unknown_retired"], 0)
        self.assertEqual(overlap["custom_learned"], 2)
        self.assertEqual(overlap["retired_learned"], 1)
        self.assertEqual(overlap["custom_retired"], 1)
        snaps = self.run_tile_harness(page, r"""
quality('use_unknown').dispatch('click');snap('qualityUnknown');
quality('timestamp_after_snapshot').dispatch('click');snap('qualityFuture');
byId['empty-clear'].dispatch('click');snap('qualityCleared');
overlap('evidence_source_proven_last_used_custom').dispatch('click');snap('overlapCell');
overlap('custom_retired').dispatch('click');snap('overlapPair');
byId.q.value='';byId.q.dispatch('input');
tile('total').dispatch('click');
compare('proven_system').dispatch('click');snap('compareOne');
compare('retired_custom').dispatch('click');snap('compareTwo');
compare('unknown_custom').dispatch('click');snap('compareThird');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
pageButtons[2].dispatch('click');snap('comparePage');
byId.q.value='retired_custom';byId.q.dispatch('input');snap('compareFiltered');
byId['compare-open'].dispatch('click');snap('compareOpen');
key('Escape');snap('compareEscape');
compareRemove('proven_system').dispatch('click');snap('compareRemoved');
byId['command-open'].dispatch('click');setCommand('clear compare');snap('compareCommand');
commandAction('Clear compare').dispatch('click');snap('compareCleared');
""")
        self.assertEqual(snaps["qualityUnknown"]["matching"],
                         ["unknown_custom", "unknown_system"])
        self.assertEqual(snaps["qualityUnknown"]["qualityPressed"], ["use_unknown:2"])
        self.assertEqual(snaps["qualityFuture"]["matching"], [])
        self.assertFalse(snaps["qualityFuture"]["emptyHidden"])
        self.assertEqual(len(snaps["qualityCleared"]["matching"]), 6)
        self.assertEqual(snaps["overlapCell"]["matching"], ["proven_custom"])
        self.assertEqual(snaps["overlapCell"]["overlapPressed"],
                         ["evidence_source_proven_last_used_custom:1"])
        self.assertEqual(snaps["overlapPair"]["matching"], ["retired_custom"])
        self.assertEqual(snaps["compareOne"]["compare"]["selected"], ["proven_system"])
        self.assertTrue(snaps["compareOne"]["compare"]["openDisabled"])
        self.assertEqual(sorted(snaps["compareTwo"]["compare"]["selected"]),
                         ["proven_system", "retired_custom"])
        self.assertFalse(snaps["compareTwo"]["compare"]["trayHidden"])
        self.assertEqual(sorted(snaps["compareThird"]["compare"]["selected"]),
                         ["proven_system", "retired_custom"])
        self.assertIn("Compare holds two skills",
                      snaps["compareThird"]["compare"]["status"])
        self.assertEqual(sorted(snaps["comparePage"]["compare"]["selected"]),
                         ["proven_system", "retired_custom"])
        self.assertEqual(snaps["compareFiltered"]["matching"], ["retired_custom"])
        self.assertEqual(len(snaps["compareFiltered"]["compare"]["names"]), 2)
        self.assertTrue(any("proven_system" in name
                            for name in snaps["compareFiltered"]["compare"]["names"]))
        opened = snaps["compareOpen"]["compare"]
        self.assertTrue(opened["dialogOpen"])
        self.assertEqual(snaps["compareOpen"]["focused"], "compare-close")
        self.assertEqual([row[0] for row in opened["rows"]],
                         ["Title", "Skill name", "Category", "Source", "Status",
                          "Evidence", "Configured in prompt", "Learned", "Custom",
                          "Preferred", "Amends", "Last used (UTC)"])
        self.assertEqual(opened["rows"][1],
                         ["Skill name", "proven_system", "retired_custom"])
        self.assertEqual(opened["rows"][4], ["Status", "Installed", "Retired"])
        self.assertEqual(opened["rows"][9][1], "Not recorded in supplied data")
        self.assertFalse(snaps["compareEscape"]["compare"]["dialogOpen"])
        self.assertEqual(snaps["compareEscape"]["focused"], "compare-open")
        self.assertEqual(snaps["compareRemoved"]["compare"]["selected"],
                         ["retired_custom"])
        self.assertEqual(snaps["compareRemoved"]["focused"], "compare-clear")
        self.assertEqual(snaps["compareCommand"]["command"]["actions"], ["Clear compare"])
        self.assertEqual(snaps["compareCleared"]["compare"]["selected"], [])
        self.assertTrue(snaps["compareCleared"]["compare"]["trayHidden"])
        self.assertEqual(snaps["compareCleared"]["focused"], "command-open")
        for forbidden in ("localStorage", "sessionStorage", "indexedDB",
                          "history.pushState", "location.hash", "innerHTML", "eval("):
            self.assertNotIn(forbidden, page)

    def test_data_quality_preferred_known_warnings_and_future(self):
        make(self.root, "a", "future_skill")
        data = d.build_inventory(
            [("custom", self.root)], {"future_skill": 1767225600000},
            {"future_skill"})
        data["generated_utc"] = "2025-01-01T00:00:00Z"
        data["errors"] = ["Synthetic warning"]
        page = d.render_html(data)
        self.assertIn('data-quality-item="warnings"', page)
        self.assertIn('data-quality-count="1"', page)
        self.assertIn('data-quality-item="preferred_recorded"', page)
        quality = {b["data-quality"]: int(b["data-quality-count"])
                   for b in self.parse_state_buttons(page, "quality-button")}
        self.assertEqual(quality["timestamp_after_snapshot"], 1)

    def test_copy_skill_name_success_failure_focus_and_state(self):
        page = d.render_html(self.inspect_fixture_data(True))
        for marker in ('id="detail-copy-name"', 'id="detail-copy-status"',
                       'Copy skill name', 'navigator.clipboard.writeText'):
            self.assertIn(marker, page)
        snaps = self.run_tile_harness(page, r"""
byId.q.value='learned_custom';byId.q.dispatch('input');
details('learned_custom').dispatch('click');
byId['detail-copy-name'].focus();
await byId['detail-copy-name'].dispatch('click');snap('copied');
setClipboardFail(true);
await byId['detail-copy-name'].dispatch('click');snap('failed');
""")
        self.assertEqual(snaps["copied"]["clipboardText"], "learned_custom")
        self.assertEqual(snaps["copied"]["copyStatus"],
                         "Copied skill name: learned_custom")
        self.assertEqual(snaps["copied"]["focused"], "detail-copy-name")
        self.assertTrue(snaps["copied"]["dialog"]["open"])
        self.assertEqual(snaps["failed"]["copyStatus"],
                         "Copy failed. Skill name: learned_custom")
        self.assertEqual(snaps["failed"]["focused"], "detail-copy-name")
        self.assertEqual(snaps["failed"]["q"], "learned_custom")
        self.assertEqual(snaps["failed"]["matching"], snaps["copied"]["matching"])
        self.assertTrue(snaps["failed"]["dialog"]["open"])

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
                       "breakdowns, active filter chips, sticky results toolbar, Cards Compact Minimal Table density",
                       "flag and timestamp age filters, dynamic facet counts",
                       "detail dialog with same category list, amendment target jump",
                       "insight presets, data quality panel, overlap matrix, compare two skills, Group by None Category Source Evidence Status, structured search qualifiers",
                       "copy skill name, command menu, Fields disclosure",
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
    def group_fixture_page(self):
        system = Path(self.tmp.name) / "gsystem"; system.mkdir()
        custom = Path(self.tmp.name) / "gcustom"; custom.mkdir()
        rows = [
            (system, "a", "a_alpha1", "Zulu", "Alpha", True, ""),
            (system, "b", "b_alpha2", "Alpha title", "Alpha", True, ""),
            (system, "c", "c_beta1", "Bravo", "Beta", False, ""),
            (system, "d", "d_gamma1", "Delta", "Gamma", False, ""),
            (custom, "e", "e_alpha3", "Mike", "Alpha", False,
             ""),
            (custom, "f", "f_beta2", "Yankee", "Beta", True,
             "skill_improvement:\n  managed: true\n  status: active\n"),
            (custom, "g", "g_beta3", "Charlie", "Beta", True,
             "skill_improvement:\n  managed: true\n  status: retired\n"),
            (custom, "h", "h_gamma2", "Echo", "Gamma", False, ""),
        ]
        for root, folder, name, title, category, prompt, extra in rows:
            if name == "a_alpha1":
                extra += "amends:\n  skill: h_gamma2\n"
            path = make(root, folder, name, extra=extra)
            text = (path / "skill.yaml").read_text()
            text = text.replace('title: "Demo <Skill>"', f'title: "{title}"')
            text = text.replace("category: Demo", f"category: {category}")
            if not prompt:
                text = text.replace("include_in_prompt: true",
                                    "include_in_prompt: false")
            (path / "skill.yaml").write_text(text)
        data = d.build_inventory(
            [("system", system), ("custom", custom)],
            {"a_alpha1": 1767225600000, "f_beta2": 1767225600000})
        return d.render_html(data)


    def test_related_same_category_no_top_snapshot_and_breakdown_percent(self):
        page = d.render_html(self.inspect_fixture_data(True))
        breakdowns = {(b["data-breakdown-field"], b["data-breakdown-value"]): b
                      for b in self.parse_breakdowns(page)}
        expected_percent = {
            ("category", "Demo"): "71.4", ("category", "Archive"): "28.6",
            ("source", "custom"): "42.9", ("source", "system"): "57.1",
            ("status", "installed"): "85.7", ("status", "retired"): "14.3",
            ("evidence", "proven_last_used"): "71.4",
            ("evidence", "configured_in_prompt"): "14.3",
            ("evidence", "unknown"): "14.3",
        }
        for key, percent in expected_percent.items():
            with self.subTest(breakdown=key):
                self.assertEqual(breakdowns[key]["data-breakdown-percent"], percent)
        self.assertIn("5 skills (71.4%)", page)
        self.assertIn("3 skills (42.9%)", page)
        self.assertIn("Exact count comes first", page)
        self.assertIn("Tile counts overlap. Do not add tile counts together.", page)
        self.assertIn("Other skills in same category", page)
        self.assertIn("Category match only", page)
        self.assertNotIn("similar", page.lower())
        self.assertNotIn("Snapshot generated", page)
        self.assertNotIn('id="snapshot-local"', page)
        self.assertNotIn('id="snapshot-age"', page)
        self.assertNotIn("Snapshot freshness", page)
        import datetime as dt
        def fixed_ms(text):
            return int(dt.datetime.fromisoformat(
                text.replace("Z", "+00:00")).timestamp() * 1000)

        def skill(name, title, category):
            return {"name": name, "title": title,
                    "description": f"Synthetic {title}.", "category": category,
                    "source": "system", "status": "installed",
                    "include_in_prompt": True, "learned": False,
                    "custom": False, "preferred": False, "amends": None,
                    "last_used_utc": None,
                    "use_evidence": "configured_in_prompt"}
        skills = [skill(f"skill_{i:02d}", f"Skill {i:02d}", "Long Category")
                  for i in range(30)]
        skills.append(skill("other_one", "Other One", "Other"))
        skills.append(skill("other_two", "Other Two", "Other"))
        skills.append(skill("unique_one", "Unique One", "Unique"))
        data = {"schema_version": 1, "generated_utc": "2026-01-01T00:00:00Z",
                "totals": {"skills": len(skills),
                           "by_source": {"system": len(skills)},
                           "by_status": {"installed": len(skills)},
                           "by_use_evidence": {
                               "configured_in_prompt": len(skills)},
                           "by_category": {"Long Category": 30, "Other": 2,
                                           "Unique": 1},
                           "learned": 0, "custom": 0, "amendments": 0,
                           "preferred_known": True},
                "evidence_notes": ["Synthetic evidence note."],
                "skills": skills, "errors": []}
        long_page = d.render_html(data)
        self.assertIn("30 skills (90.9%)", long_page)
        self.assertIn(".related-list{display:grid", long_page)
        self.assertIn("max-height:264px;overflow:auto", long_page)
        snaps = self.run_tile_harness(long_page, r"""
group('category').dispatch('click');
view('minimal').dispatch('click');
theme('dark').dispatch('click');
byId.sort.value='name';byId.sort.dispatch('change');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
details('skill_00').dispatch('click');snap('related');
related('skill_29').dispatch('click');snap('jumped');
details('unique_one').dispatch('click');snap('unique');
""", fixed_now_ms=fixed_ms("2026-01-02T00:00:00Z"))
        related = snaps["related"]["dialog"]
        self.assertEqual(
            related["relatedSummary"],
            "29 other skills in category Long Category. Category match only.")
        self.assertEqual(len(related["related"]), 29)
        self.assertEqual(related["related"][0]["name"], "skill_01")
        self.assertEqual(related["related"][-1]["name"], "skill_29")
        self.assertTrue(all(item["className"] == "related-button"
                            for item in related["related"]))
        jumped = snaps["jumped"]
        self.assertIn("skill_29", jumped["visible"])
        self.assertEqual(jumped["focused"], "card:skill_29")
        self.assertEqual(jumped["highlighted"], ["skill_29"])
        self.assertEqual(jumped["groupPressed"], ["category"])
        self.assertTrue(jumped["minimalView"])
        self.assertEqual(jumped["theme"], "dark")
        self.assertEqual(jumped["sort"], "name")
        self.assertEqual(jumped["pageSize"], "2")
        self.assertFalse(jumped["dialog"]["open"])
        unique = snaps["unique"]["dialog"]
        self.assertEqual(
            unique["relatedSummary"],
            "0 other skills in category Unique. Category match only.")
        self.assertEqual(unique["related"],
                         [{"name": "", "text": "No other skills in this category.",
                           "label": "", "className": "muted"}])

    def test_table_view_headers_rows_group_fields_compare_details_empty_print(self):
        page = self.group_fixture_page()
        for marker in ('data-view="table"', '>Table</button>',
                       'id="table-head" class="table-head" role="row"',
                       '<span role="columnheader">Skill</span>',
                       '<span role="columnheader">Category</span>',
                       '<span role="columnheader">Source</span>',
                       '<span role="columnheader">Evidence</span>',
                       '<span role="columnheader">Last used</span>',
                       '<span role="columnheader">Actions</span>',
                       'class="table-cell skill-cell" data-label="Skill"',
                       'class="table-cell category-cell" data-label="Category"',
                       'class="table-cell source-cell" data-label="Source"',
                       'class="table-cell evidence-cell" data-label="Evidence"',
                       'class="table-cell last-used-cell" data-label="Last used"',
                       'class="table-cell actions-cell" data-label="Actions"',
                       '.grid.table-view>.table-head{display:grid',
                       '@media(max-width:839px){.grid.table-view>.table-head{display:none}',
                       'content:attr(data-label)',
                       '.grid.table-view .card{display:block!important}',
                       "['table','Table']", "heading.setAttribute('role','row')"):
            self.assertIn(marker, page)
        self.assertEqual(page.count('class="table-cell skill-cell"'), 8)
        self.assertEqual(page.count('class="table-cell actions-cell"'), 8)
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        self.assertIn("Changing density, theme or Fields keeps the same set,\n  page, sort and filters. Changing group keeps the same set, sort and filters\n  and returns to page one.", readme)
        snaps = self.run_tile_harness(page, r"""
byId['page-size'].value='2';byId['page-size'].dispatch('change');
group('category').dispatch('click');pageButtons[2].dispatch('click');snap('groupPage2');
view('table').dispatch('click');snap('tableGrouped');
compare('a_alpha1').dispatch('click');compare('c_beta1').dispatch('click');snap('tableCompare');
details('a_alpha1').dispatch('click');snap('tableDetails');key('Escape');snap('tableDetailsClosed');
field('description').checked=false;field('description').dispatch('change');
field('tags').checked=false;field('tags').dispatch('change');
field('last-used').checked=false;field('last-used').dispatch('change');snap('tableFieldsOff');
theme('dark').dispatch('click');snap('tableDark');
byId.q.value='zzz';byId.q.dispatch('input');snap('tableEmpty');
byId.q.value='';byId.q.dispatch('input');snap('tableRestored');
byId['command-open'].dispatch('click');setCommand('density table');snap('tableCommand');
commandAction('Set density: Table').dispatch('click');snap('tableCommandRun');
view('cards').dispatch('click');snap('cardsAgain');
""")
        grouped = snaps["groupPage2"]
        table = snaps["tableGrouped"]
        self.assertTrue(table["tableView"])
        self.assertFalse(table["tableHeadHidden"])
        self.assertTrue(table["tableHeadFirst"])
        self.assertEqual(table["listRole"], "table")
        self.assertEqual(set(table["cardRoles"]), {"row"})
        self.assertEqual(table["viewPressed"], ["table"])
        for key in ("visible", "matching", "page", "sort", "filters",
                    "screenHeadings", "printHeadings"):
            self.assertEqual(table[key], grouped[key], key)
        self.assertEqual(snaps["tableCompare"]["compare"]["selected"],
                         ["a_alpha1", "c_beta1"])
        self.assertTrue(snaps["tableDetails"]["dialog"]["open"])
        self.assertEqual(snaps["tableDetails"]["dialog"]["name"], "a_alpha1")
        self.assertFalse(snaps["tableDetailsClosed"]["dialog"]["open"])
        self.assertTrue(snaps["tableFieldsOff"]["fields"]["hideDescription"])
        self.assertTrue(snaps["tableFieldsOff"]["fields"]["hideTags"])
        self.assertTrue(snaps["tableFieldsOff"]["fields"]["hideLastUsed"])
        self.assertEqual(snaps["tableDark"]["theme"], "dark")
        self.assertEqual(snaps["tableDark"]["matching"], table["matching"])
        self.assertTrue(snaps["tableEmpty"]["emptyHidden"] is False)
        self.assertTrue(snaps["tableEmpty"]["tableHeadHidden"])
        self.assertEqual(snaps["tableEmpty"]["matching"], [])
        self.assertFalse(snaps["tableRestored"]["tableHeadHidden"])
        self.assertEqual(snaps["tableCommand"]["command"]["actions"],
                         ["Set density: Table"])
        self.assertEqual(snaps["tableCommandRun"]["focused"], "view:table")
        self.assertEqual(snaps["tableCommandRun"]["viewPressed"], ["table"])
        self.assertFalse(snaps["cardsAgain"]["tableView"])
        self.assertEqual(snaps["cardsAgain"]["listRole"], "list")
        self.assertEqual(set(snaps["cardsAgain"]["cardRoles"]), {"listitem"})

    def test_group_by_exact_order_split_print_jump_and_preservation(self):
        page = self.group_fixture_page()
        for marker in ('aria-label="Group skills"', 'data-group="none"',
                       'data-group="category"', 'data-group="source"',
                       'data-group="evidence"', 'data-group="status"',
                       ".group-heading{grid-column:1/-1",
                       ".group-print-heading{display:none}",
                       ".group-heading{display:none!important}",
                       ".group-print-heading{display:block!important",
                       "Group by: '+label"):
            self.assertIn(marker, page)
        snaps = self.run_tile_harness(page, r"""
compare('a_alpha1').dispatch('click');compare('h_gamma2').dispatch('click');
byId['page-size'].value='2';byId['page-size'].dispatch('change');
group('category').dispatch('click');snap('cat1');
pageButtons[2].dispatch('click');snap('cat2');
pageButtons[2].dispatch('click');snap('cat3');
pageButtons[2].dispatch('click');snap('cat4');
byId.sort.value='name';byId.sort.dispatch('change');snap('catNameSort');
byId.sort.value='title';byId.sort.dispatch('change');
byId.category.value='Beta';byId.category.dispatch('change');snap('catFiltered');
tile('custom').dispatch('click');snap('catTile');
preset('custom_learned').dispatch('click');snap('catPreset');
group('evidence').dispatch('click');snap('evidencePreset');
byId['active-chips'].children.at(-1).dispatch('click');snap('evidenceAll');
group('source').dispatch('click');snap('sourceAll');
group('status').dispatch('click');snap('statusAll');
group('category').dispatch('click');
view('list').dispatch('click');snap('compactGrouped');
view('minimal').dispatch('click');
field('description').checked=false;field('description').dispatch('change');
snap('minimalGrouped');
byId.q.value='zzz';byId.q.dispatch('input');snap('emptyGrouped');
byId.q.value='';byId.q.dispatch('input');
amendment('h_gamma2').dispatch('click');snap('groupedJump');
byId['command-open'].dispatch('click');setCommand('group by evidence');
snap('commandGroup');
commandAction('Group by: Evidence').dispatch('click');snap('commandGrouped');
group('none').dispatch('click');snap('noneGrouped');
""")
        self.assertEqual(snaps["cat1"]["groupPressed"], ["category"])
        self.assertEqual(snaps["cat1"]["visible"], ["b_alpha2", "e_alpha3"])
        self.assertEqual(snaps["cat1"]["matching"],
                         ["b_alpha2", "e_alpha3", "a_alpha1",
                          "c_beta1", "g_beta3", "f_beta2",
                          "d_gamma1", "h_gamma2"])
        self.assertEqual(snaps["cat1"]["screenHeadings"],
                         ["Category: Alpha (3 matching)"])
        self.assertEqual(snaps["cat1"]["printHeadings"],
                         ["Category: Alpha (3 matching)",
                          "Category: Beta (3 matching)",
                          "Category: Gamma (2 matching)"])
        self.assertEqual(snaps["cat1"]["compare"]["selected"],
                         ["h_gamma2", "a_alpha1"])
        self.assertIn("Grouped by Category", snaps["cat1"]["shown"])
        self.assertEqual(snaps["cat2"]["visible"], ["a_alpha1", "c_beta1"])
        self.assertEqual(snaps["cat2"]["screenHeadings"],
                         ["Category: Alpha (3 matching, continued)",
                          "Category: Beta (3 matching)"])
        self.assertEqual(snaps["cat3"]["visible"], ["g_beta3", "f_beta2"])
        self.assertEqual(snaps["cat3"]["screenHeadings"],
                         ["Category: Beta (3 matching, continued)"])
        self.assertEqual(snaps["cat4"]["visible"], ["d_gamma1", "h_gamma2"])
        self.assertEqual(snaps["cat4"]["screenHeadings"],
                         ["Category: Gamma (2 matching)"])
        for key in ("cat1", "cat2", "cat3", "cat4"):
            self.assertEqual(len(snaps[key]["printHeadings"]), 3)
        self.assertEqual(snaps["catNameSort"]["matching"],
                         ["a_alpha1", "b_alpha2", "e_alpha3",
                          "c_beta1", "f_beta2", "g_beta3",
                          "d_gamma1", "h_gamma2"])
        self.assertEqual(snaps["catFiltered"]["matching"],
                         ["c_beta1", "g_beta3", "f_beta2"])
        self.assertEqual(snaps["catFiltered"]["screenHeadings"],
                         ["Category: Beta (3 matching)"])
        self.assertIn("Beta:Beta (3)", snaps["catFiltered"]["options"]["category"])
        self.assertEqual(snaps["catTile"]["matching"],
                         ["g_beta3", "f_beta2", "e_alpha3", "h_gamma2"])
        self.assertEqual(snaps["catTile"]["printHeadings"],
                         ["Category: Beta (2 matching)",
                          "Category: Alpha (1 matching)",
                          "Category: Gamma (1 matching)"])
        self.assertEqual(snaps["catPreset"]["matching"], ["g_beta3", "f_beta2"])
        self.assertEqual(snaps["catPreset"]["presetPressed"],
                         ["custom_learned:2"])
        self.assertEqual(snaps["evidencePreset"]["matching"],
                         ["f_beta2", "g_beta3"])
        self.assertEqual(snaps["evidencePreset"]["printHeadings"],
                         ["Evidence: Proven last used (1 matching)",
                          "Evidence: Configured in prompt (1 matching)"])
        self.assertEqual(snaps["evidenceAll"]["matching"],
                         ["f_beta2", "a_alpha1", "b_alpha2", "g_beta3",
                          "c_beta1", "d_gamma1", "h_gamma2", "e_alpha3"])
        self.assertEqual(snaps["evidenceAll"]["printHeadings"],
                         ["Evidence: Proven last used (2 matching)",
                          "Evidence: Configured in prompt (2 matching)",
                          "Evidence: Use unknown (4 matching)"])
        self.assertEqual(snaps["sourceAll"]["printHeadings"],
                         ["Source: Custom (4 matching)",
                          "Source: System (4 matching)"])
        self.assertEqual(snaps["statusAll"]["printHeadings"],
                         ["Status: Installed (7 matching)",
                          "Status: Retired (1 matching)"])
        self.assertTrue(snaps["compactGrouped"]["listView"])
        self.assertEqual(snaps["compactGrouped"]["screenHeadings"],
                         ["Category: Alpha (3 matching)"])
        self.assertTrue(snaps["minimalGrouped"]["minimalView"])
        self.assertTrue(snaps["minimalGrouped"]["fields"]["hideDescription"])
        self.assertEqual(snaps["minimalGrouped"]["screenHeadings"],
                         ["Category: Alpha (3 matching)"])
        self.assertEqual(snaps["emptyGrouped"]["screenHeadings"], [])
        self.assertEqual(snaps["emptyGrouped"]["printHeadings"], [])
        self.assertFalse(snaps["emptyGrouped"]["emptyHidden"])
        jump = snaps["groupedJump"]
        self.assertEqual(jump["page"], "Page 4 of 4")
        self.assertEqual(jump["visible"], ["d_gamma1", "h_gamma2"])
        self.assertEqual(jump["focused"], "card:h_gamma2")
        self.assertEqual(jump["highlighted"], ["h_gamma2"])
        self.assertEqual(jump["groupPressed"], ["category"])
        self.assertEqual(jump["compare"]["selected"], ["h_gamma2", "a_alpha1"])
        self.assertEqual(snaps["commandGroup"]["command"]["actions"],
                         ["Group by: Evidence"])
        self.assertEqual(snaps["commandGrouped"]["groupPressed"], ["evidence"])
        self.assertEqual(snaps["commandGrouped"]["focused"], "group:evidence")
        self.assertEqual(snaps["noneGrouped"]["screenHeadings"], [])
        self.assertEqual(snaps["noneGrouped"]["printHeadings"], [])

    def state_matrix_inventory(self):
        categories = [f"Category {index}" for index in range(9)] + [
            "LongCategory" * 8]
        proven_dates = [
            "2025-12-15T00:00:00Z", "2025-11-01T00:00:00Z",
            "2025-08-01T00:00:00Z", "2025-01-01T00:00:00Z",
            "2026-01-02T00:00:00Z"]
        skills = []
        for index in range(500):
            residue = index % 5
            evidence = ("proven_last_used" if residue == 0 else
                        "configured_in_prompt" if residue in (1, 2)
                        else "unknown")
            prompt = evidence == "configured_in_prompt" or (
                evidence == "proven_last_used" and index % 2 == 0)
            title = f"Skill {index:03d}"
            description = f"Synthetic state matrix skill cohort{index % 20}."
            if index == 499:
                title = "LongTitle" * 20 + " 499"
                description = "LongDescription" * 100 + " needle499"
            amends = None
            if index % 50 == 0:
                amends = "skill_499"
            elif index % 50 == 25:
                amends = "missing_target"
            skills.append({
                "name": f"skill_{index:03d}", "title": title,
                "description": description,
                "category": categories[index % 10],
                "source": "custom" if residue in (0, 1) else "system",
                "status": "retired" if index % 10 == 7 else "installed",
                "include_in_prompt": prompt,
                "learned": index % 4 == 0,
                "custom": residue in (0, 1),
                "preferred": index % 7 == 0,
                "amends": amends,
                "last_used_utc": (proven_dates[(index // 5) % 5]
                                  if evidence == "proven_last_used" else None),
                "use_evidence": evidence,
            })
        def counts(field):
            return {value: sum(skill[field] == value for skill in skills)
                    for value in sorted({skill[field] for skill in skills})}
        return {
            "schema_version": 1, "generated_utc": "2026-01-01T00:00:00Z",
            "totals": {
                "skills": 500, "by_source": counts("source"),
                "by_status": counts("status"),
                "by_use_evidence": counts("use_evidence"),
                "by_category": counts("category"),
                "learned": sum(skill["learned"] for skill in skills),
                "custom": sum(skill["custom"] for skill in skills),
                "amendments": sum(bool(skill["amends"]) for skill in skills),
                "preferred_known": True,
            },
            "evidence_notes": ["Synthetic evidence note."],
            "skills": skills,
            "errors": [f"Synthetic collection warning {index}."
                       for index in range(3)],
        }

    def test_state_matrix_500_exact_totals_facets_group_table_and_search(self):
        started = time.perf_counter()
        data = self.state_matrix_inventory()
        skills = data["skills"]
        long_category = "LongCategory" * 8
        self.assertEqual(data["totals"], {
            "skills": 500,
            "by_source": {"custom": 200, "system": 300},
            "by_status": {"installed": 450, "retired": 50},
            "by_use_evidence": {"configured_in_prompt": 200,
                                "proven_last_used": 100, "unknown": 200},
            "by_category": {**{f"Category {index}": 50 for index in range(9)},
                            long_category: 50},
            "learned": 125, "custom": 200, "amendments": 20,
            "preferred_known": True,
        })
        page = d.render_html(data)
        tiles, cards = self.parse_tiles_and_cards(page)
        self.assertEqual(len(cards), 500)
        self.assertEqual(
            {tile["data-tile-filter"]: int(tile["data-tile-count"])
             for tile in tiles},
            {"total": 500, "proven_last_used": 100,
             "configured_in_prompt": 200, "unknown": 200, "custom": 200,
             "learned": 125, "retired": 50, "amendments": 20})
        predicates = {
            "total": lambda card: True,
            "proven_last_used": lambda card: card["data-evidence"] == "proven_last_used",
            "configured_in_prompt": lambda card: card["data-evidence"] == "configured_in_prompt",
            "unknown": lambda card: card["data-evidence"] == "unknown",
            "custom": lambda card: card["data-custom"] == "true",
            "learned": lambda card: card["data-learned"] == "true",
            "retired": lambda card: card["data-status"] == "retired",
            "amendments": lambda card: card["data-amendment"] == "true",
        }
        for tile in tiles:
            key = tile["data-tile-filter"]
            with self.subTest(tile=key):
                self.assertEqual(sum(predicates[key](card) for card in cards),
                                 int(tile["data-tile-count"]))
        breakdowns = {
            (item["data-breakdown-field"], item["data-breakdown-value"]):
            (int(item["data-breakdown-count"]),
             item["data-breakdown-percent"])
            for item in self.parse_breakdowns(page)}
        expected_breakdowns = {}
        for index in range(9):
            expected_breakdowns[("category", f"Category {index}")] = (50, "10.0")
        expected_breakdowns[("category", long_category)] = (50, "10.0")
        expected_breakdowns.update({
            ("source", "custom"): (200, "40.0"),
            ("source", "system"): (300, "60.0"),
            ("status", "installed"): (450, "90.0"),
            ("status", "retired"): (50, "10.0"),
            ("evidence", "configured_in_prompt"): (200, "40.0"),
            ("evidence", "proven_last_used"): (100, "20.0"),
            ("evidence", "unknown"): (200, "40.0"),
        })
        self.assertEqual(breakdowns, expected_breakdowns)
        self.assertEqual(
            {item["data-preset"]: int(item["data-preset-count"])
             for item in self.parse_presets(page)},
            {"custom_learned": 50, "retired_configured": 50,
             "installed_unknown": 200, "learned_unknown": 50,
             "amendment_target_missing": 10})
        self.assertEqual(
            {item["data-quality"]: int(item["data-quality-count"])
             for item in self.parse_state_buttons(page, "quality-button")},
            {"amendment_target_missing": 10,
             "timestamp_after_snapshot": 20, "use_unknown": 200,
             "retired_configured": 50})
        quality_items = {
            key: int(count) for key, count in re.findall(
                r'data-quality-item="([^"]+)" data-quality-label="[^"]+" '
                r'data-quality-count="(\d+)"', page)}
        self.assertEqual(quality_items,
                         {"warnings": 3, "preferred_recorded": 500})
        overlap = {item["data-overlap-label"]: int(item["data-overlap-count"])
                   for item in self.parse_state_buttons(page, "overlap-button")}
        evidence_labels = {"proven_last_used": "Proven last used",
                           "configured_in_prompt": "Configured in prompt (not proof of use)",
                           "unknown": "Use unknown"}
        expected_overlap = {}
        for evidence, label in evidence_labels.items():
            for source in ("custom", "system"):
                expected_overlap[f"{label} and {source.title()}"] = sum(
                    skill["use_evidence"] == evidence
                    and skill["source"] == source for skill in skills)
            for status in ("installed", "retired"):
                expected_overlap[f"{label} and {status.title()}"] = sum(
                    skill["use_evidence"] == evidence
                    and skill["status"] == status for skill in skills)
        expected_overlap.update({
            "Custom and Learned": 50, "Retired and Learned": 0,
            "Custom and Retired": 0})
        self.assertEqual(overlap, expected_overlap)

        snaps = self.run_tile_harness(page, r"""
snap('initial');
byId['page-size'].value='48';byId['page-size'].dispatch('change');
pageButtons[3].dispatch('click');snap('lastPage');
pageButtons[0].dispatch('click');snap('firstPage');
group('category').dispatch('click');view('table').dispatch('click');
snap('groupedTablePage1');
pageButtons[2].dispatch('click');snap('groupedTablePage2');
group('none').dispatch('click');view('cards').dispatch('click');
byId.q.value='cohort7';byId.q.dispatch('input');snap('searchCohort');
byId.q.value='category:longcategory source:system evidence:unknown';
byId.q.dispatch('input');snap('searchStructured');
byId.q.value='name:skill_49 is:preferred';byId.q.dispatch('input');
snap('searchPreferred');
byId.q.value='needle499';byId.q.dispatch('input');snap('searchNeedle');
details('skill_499').dispatch('click');snap('longDetails');
key('Escape');
byId.q.value='';byId.q.dispatch('input');
byId.source.value='custom';byId.source.dispatch('change');
byId.category.value='Category 0';byId.category.dispatch('change');
snap('dynamicFacets');
tile('learned').dispatch('click');snap('tileLearned');
group('category').dispatch('click');view('table').dispatch('click');
byId.q.value='zzz-state-matrix';byId.q.dispatch('input');
snap('zeroGroupedTable');
byId['empty-clear'].dispatch('click');snap('restored');
theme('dark').dispatch('click');snap('darkRestored');
""")
        elapsed = time.perf_counter() - started
        self.assertGreaterEqual(elapsed, 0)
        initial = snaps["initial"]
        self.assertEqual(len(initial["matching"]), 500,
                         f"state matrix measured {elapsed:.3f}s")
        self.assertEqual(initial["visible"],
                         ["skill_499"] +
                         [f"skill_{index:03d}" for index in range(11)])
        self.assertEqual(initial["page"], "Page 1 of 42")
        self.assertEqual(initial["options"]["source"],
                         [":All (500)", "custom:Custom (200)",
                          "system:System (300)"])
        self.assertEqual(initial["options"]["status"],
                         [":All (500)", "installed:Installed (450)",
                          "retired:Retired (50)"])
        self.assertEqual(initial["options"]["evidence"], [
            ":All (500)",
            "configured_in_prompt:Configured in prompt (not proof of use) (200)",
            "proven_last_used:Proven last used (100)",
            "unknown:Use unknown (200)"])
        self.assertEqual(initial["options"]["category"],
                         [":All (500)"] +
                         [f"Category {index}:Category {index} (50)"
                          for index in range(9)] +
                         [f"{long_category}:{long_category} (50)"])
        self.assertEqual(initial["options"]["flag"], [
            ":All flags (500)", "learned:Learned (125)",
            "custom:Custom (200)", "retired:Retired (50)",
            "amendments:Amendments (20)",
            "amendment_target_missing:Amendment target missing (10)",
            "configured_in_prompt:Configured in prompt (250)",
            "preferred:Preferred (72)"])
        self.assertEqual(initial["options"]["recency"], [
            ":All timestamp ages (500)",
            "within_30:Within 30 days of snapshot (20)",
            "days_31_90:31 to 90 days before snapshot (20)",
            "days_91_180:91 to 180 days before snapshot (20)",
            "over_180:More than 180 days before snapshot (20)",
            "none:No proven timestamp (400)",
            "future:Timestamp after snapshot (20)"])
        self.assertEqual(snaps["lastPage"]["page"], "Page 11 of 11")
        self.assertEqual(snaps["lastPage"]["visible"],
                         [f"skill_{index:03d}" for index in range(479, 499)])
        self.assertEqual(snaps["firstPage"]["page"], "Page 1 of 11")
        self.assertEqual(len(snaps["firstPage"]["visible"]), 48)

        categories = [f"Category {index}" for index in range(9)] + [
            long_category]
        grouped_expected = []
        for category in categories:
            grouped_expected.extend(
                skill["name"] for skill in sorted(
                    (skill for skill in skills
                     if skill["category"] == category),
                    key=lambda skill: (skill["title"].lower(), skill["name"])))
        grouped = snaps["groupedTablePage1"]
        self.assertEqual(grouped["matching"], grouped_expected)
        self.assertEqual(grouped["visible"], grouped_expected[:48])
        self.assertTrue(grouped["tableView"])
        self.assertTrue(grouped["tableHeadFirst"])
        self.assertFalse(grouped["tableHeadHidden"])
        self.assertEqual(grouped["listRole"], "table")
        self.assertEqual(set(grouped["cardRoles"]), {"row"})
        self.assertEqual(grouped["screenHeadings"],
                         ["Category: Category 0 (50 matching)"])
        self.assertEqual(grouped["printHeadings"], [
            f"Category: {category} (50 matching)"
            for category in categories])
        grouped_page2 = snaps["groupedTablePage2"]
        self.assertEqual(grouped_page2["visible"], grouped_expected[48:96])
        self.assertEqual(grouped_page2["screenHeadings"], [
            "Category: Category 0 (50 matching, continued)",
            "Category: Category 1 (50 matching)"])
        self.assertEqual(grouped_page2["printHeadings"],
                         grouped["printHeadings"])
        self.assertEqual(snaps["searchCohort"]["matching"],
                         [f"skill_{index:03d}"
                          for index in range(7, 500, 20)])
        self.assertEqual(snaps["searchStructured"]["matching"],
                         ["skill_499"] +
                         [f"skill_{index:03d}"
                          for index in range(9, 499, 10)])
        self.assertEqual(snaps["searchPreferred"]["matching"],
                         ["skill_490", "skill_497"])
        self.assertEqual(snaps["searchNeedle"]["matching"], ["skill_499"])
        long_details = snaps["longDetails"]["dialog"]
        self.assertEqual(long_details["title"], "LongTitle" * 20 + " 499")
        self.assertEqual(long_details["description"],
                         "LongDescription" * 100 + " needle499")
        self.assertEqual(long_details["category"], long_category)
        self.assertEqual(long_details["relatedSummary"],
                         f"49 other skills in category {long_category}. "
                         "Category match only.")
        facets = snaps["dynamicFacets"]
        self.assertEqual(len(facets["matching"]), 50)
        self.assertEqual(facets["options"]["source"],
                         [":All (50)", "custom:Custom (50)",
                          "system:System (0)"])
        self.assertEqual(facets["options"]["status"],
                         [":All (50)", "installed:Installed (50)",
                          "retired:Retired (0)"])
        self.assertEqual(facets["options"]["evidence"], [
            ":All (50)",
            "configured_in_prompt:Configured in prompt (not proof of use) (0)",
            "proven_last_used:Proven last used (50)",
            "unknown:Use unknown (0)"])
        self.assertEqual(facets["options"]["category"],
                         [":All (200)"] +
                         [f"Category {index}:Category {index} "
                          f"({50 if index in (0, 1, 5, 6) else 0})"
                          for index in range(9)] +
                         [f"{long_category}:{long_category} (0)"])
        self.assertEqual(facets["options"]["flag"], [
            ":All flags (50)", "learned:Learned (25)",
            "custom:Custom (50)", "retired:Retired (0)",
            "amendments:Amendments (10)",
            "amendment_target_missing:Amendment target missing (0)",
            "configured_in_prompt:Configured in prompt (50)",
            "preferred:Preferred (8)"])
        self.assertEqual(facets["options"]["recency"], [
            ":All timestamp ages (50)",
            "within_30:Within 30 days of snapshot (10)",
            "days_31_90:31 to 90 days before snapshot (10)",
            "days_91_180:91 to 180 days before snapshot (10)",
            "over_180:More than 180 days before snapshot (10)",
            "none:No proven timestamp (0)",
            "future:Timestamp after snapshot (10)"])
        learned = snaps["tileLearned"]
        self.assertEqual(len(learned["matching"]), 125)
        self.assertEqual(learned["filters"], ["", "", "", "", "", ""])
        self.assertEqual(learned["page"], "Page 1 of 3")
        self.assertEqual(learned["pageSize"], "48")
        zero = snaps["zeroGroupedTable"]
        self.assertEqual(zero["matching"], [])
        self.assertEqual(zero["screenHeadings"], [])
        self.assertEqual(zero["printHeadings"], [])
        self.assertTrue(zero["tableHeadHidden"])
        self.assertFalse(zero["emptyHidden"])
        self.assertIn("Search: zzz-state-matrix", zero["emptyMessage"])
        restored = snaps["restored"]
        self.assertEqual(restored["matching"], grouped_expected)
        self.assertTrue(restored["tableView"])
        self.assertEqual(restored["groupPressed"], ["category"])
        self.assertEqual(snaps["darkRestored"]["theme"], "dark")
        self.assertEqual(snaps["darkRestored"]["matching"], grouped_expected)

    def test_state_matrix_long_warning_zero_and_accessibility_css(self):
        data = self.state_matrix_inventory()
        page = d.render_html(data)
        long_category = "LongCategory" * 8
        for marker in (
                "LongTitle" * 20 + " 499",
                "LongDescription" * 100 + " needle499",
                long_category,
                '<a class="warning-link" href="#warnings">3 collection warnings</a>',
                '<h2 id="warnings">Collection warnings</h2>',
                "Synthetic collection warning 0.",
                "Synthetic collection warning 2.",
                ':root[data-theme="dark"]{color-scheme:dark;--bg:#111827;'
                '--card:#1f2937;--text:#f3f4f6;--muted:#c3ccd6;'
                '--line:#4b5563;--accent:#7dd3fc;--warn:#fbbf24;'
                '--selected-bg:#164e63;--line-strong:#94a3b8}',
                '@media(prefers-color-scheme:dark){'
                ':root[data-theme="system"]{color-scheme:dark;--bg:#111827;',
                '@media(forced-colors:active)',
                '--focus:Highlight;--selected:Highlight;--selected-bg:Canvas',
                'outline:2px solid Highlight',
                'border-color:ButtonText',
                '@media(prefers-reduced-motion:reduce)',
                'scroll-behavior:auto!important',
                'transition:none!important', 'animation:none!important',
                '@media(max-width:839px){.controls{grid-template-columns:1fr 1fr}'
                '.grid{grid-template-columns:1fr}',
                '@media(max-width:839px){.grid.table-view>.table-head{display:none}',
                '.grid.table-view .table-cell{display:grid;'
                'grid-template-columns:minmax(96px,32%) minmax(0,1fr)',
                'content:attr(data-label)',
                '@media(max-width:599px){.compare-table',
                '@media(max-width:599px){main{padding:var(--space-6) var(--space-4) var(--space-12)}.controls{grid-template-columns:1fr}',
                '@media(max-width:599px){dialog dl{grid-template-columns:1fr}',
                'dialog{width:min(560px,calc(100vw - 32px))',
                '.table-cell{min-width:0;overflow-wrap:anywhere}',
                'code{overflow-wrap:anywhere}',
                'dialog dd{margin:0;overflow-wrap:anywhere}',
                '.breakdown-name,.group-heading,.group-print-heading,.chip,'
                '.related-button,#detail-related-summary{overflow-wrap:anywhere}',
                '.breakdown-button>*{min-width:0}'):
            self.assertIn(marker, page)

        zero = {
            "schema_version": 1, "generated_utc": "2026-01-01T00:00:00Z",
            "totals": {"skills": 0, "by_source": {}, "by_status": {},
                       "by_use_evidence": {}, "by_category": {},
                       "learned": 0, "custom": 0, "amendments": 0,
                       "preferred_known": False},
            "evidence_notes": ["Synthetic evidence note."],
            "skills": [], "errors": [],
        }
        zero_page = d.render_html(zero)
        self.assertNotIn('<h2 id="warnings">Collection warnings</h2>', zero_page)
        self.assertNotIn('class="warning-link"', zero_page)
        zero_tiles, zero_cards = self.parse_tiles_and_cards(zero_page)
        self.assertEqual(zero_cards, [])
        self.assertEqual([int(tile["data-tile-count"]) for tile in zero_tiles],
                         [0] * 8)
        warning_zero = dict(zero)
        warning_zero["errors"] = ["Synthetic warning one.",
                                  "Synthetic warning two."]
        warning_page = d.render_html(warning_zero)
        self.assertIn(
            '<a class="warning-link" href="#warnings">'
            '2 collection warnings</a>', warning_page)
        snaps = self.run_tile_harness(warning_page, r"""
snap('initial');
view('table').dispatch('click');group('category').dispatch('click');
snap('zeroGroupedTable');
tile('learned').dispatch('click');snap('zeroTile');
""")
        self.assertEqual(snaps["initial"]["matching"], [])
        self.assertEqual(snaps["initial"]["visible"], [])
        self.assertEqual(snaps["initial"]["page"], "Page 1 of 1")
        self.assertEqual(snaps["initial"]["pageDisabled"], [True] * 8)
        self.assertFalse(snaps["initial"]["emptyHidden"])
        self.assertEqual(snaps["initial"]["emptyMessage"],
                         "No skills are in this snapshot.")
        self.assertTrue(snaps["zeroGroupedTable"]["tableView"])
        self.assertTrue(snaps["zeroGroupedTable"]["tableHeadHidden"])
        self.assertEqual(snaps["zeroGroupedTable"]["screenHeadings"], [])
        self.assertEqual(snaps["zeroGroupedTable"]["printHeadings"], [])
        self.assertEqual(snaps["zeroTile"]["pressed"], ["learned"])
        self.assertEqual(snaps["zeroTile"]["matching"], [])
        self.assertIn("Tile: Learned", snaps["zeroTile"]["emptyMessage"])


    def test_professional_ui_spec_tokens_and_layout_rules(self):
        page = d.render_html(self.inspect_fixture_data(True))
        for marker in ('--space-1:4px','--space-2:8px','--space-3:12px',
                       '--space-4:16px','--space-6:24px','--space-8:32px',
                       '--space-12:48px','--radius-3:12px',
                       'main{max-width:1296px;margin:auto;padding:var(--space-8) var(--space-6) var(--space-12)}',
                       '@media(max-width:599px)','@media(max-width:839px)',
                       '@media(min-width:1200px)',
                       ':focus-visible{outline:2px solid var(--focus);outline-offset:2px}',
                       '.section-links a{display:inline-flex;align-items:center;min-height:44px',
                       'dialog{width:min(560px,calc(100vw - 32px))',
                       '.compare-dialog{width:min(860px,calc(100vw - 32px))}',
                       'tabindex="0" aria-label="Evidence by source scroll region"',
                       '<header>','<footer>'):
            self.assertIn(marker, page)
        for banned in ('font-weight:650','font-weight:700','font-weight:750',
                       'font-weight:800','border-radius:14px','gap:10px',
                       'gap:14px','padding:9px','@media(max-width:460px)',
                       '@media(max-width:760px)','@media(max-width:900px)'):
            self.assertNotIn(banned, page)
        def lum(hexv):
            vals=[int(hexv[i:i+2],16)/255 for i in (1,3,5)]
            vals=[v/12.92 if v<=0.04045 else ((v+0.055)/1.055)**2.4
                  for v in vals]
            return 0.2126*vals[0]+0.7152*vals[1]+0.0722*vals[2]
        def ratio(a,b):
            x,y=sorted((lum(a),lum(b)),reverse=True)
            return (x+0.05)/(y+0.05)
        self.assertGreaterEqual(ratio('#64748b','#ffffff'),3)
        self.assertGreaterEqual(ratio('#94a3b8','#1f2937'),3)
        self.assertGreaterEqual(ratio('#52606d','#ffffff'),4.5)
        self.assertGreaterEqual(ratio('#c3ccd6','#1f2937'),4.5)


if __name__ == "__main__": unittest.main()
