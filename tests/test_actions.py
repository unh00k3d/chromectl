"""Finding G: the action commands — dblclick, rightclick, scroll, drag and a better expand."""
import sys
import time

import pytest


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


# --- dblclick / rightclick / modifiers ---------------------------------------------
def test_dblclick_turns_a_grid_cell_into_an_input_in_order(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("dblclick", tid, "--selector", "#cell")
        assert rc == 0, got
        assert got["ok"] is True and got["matched"] == 1
        assert got["hit"]["tag"] == "div" or got["hit"].get("name")
        assert value(jcli, tid, "window.__events.join(',')") == \
            "mousedown,mouseup,click,mousedown,mouseup,click,dblclick"
        assert value(jcli, tid, "document.querySelector('#cellinput') !== null") is True
        filled, rc = jcli("fill", tid, "7", "--selector", "#cellinput")
        assert rc == 0, filled
        assert value(jcli, tid, "document.getElementById('cellinput').value") == "7"


def test_rightclick_opens_a_custom_context_menu_that_can_be_clicked(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("rightclick", tid, "--selector", "#ctxarea")
        assert rc == 0, got
        assert got["ok"] is True and got["matched"] == 1
        assert value(jcli, tid, "window.__ctxEvents") == ["contextmenu"]
        assert value(jcli, tid, "getComputedStyle(document.getElementById('menu')).display") == "block"
        clicked, rc = jcli("click", tid, "--selector", "#paste")
        assert rc == 0, clicked
        assert value(jcli, tid, "document.getElementById('res').textContent") == "pasted"


def test_rightclick_native_context_menu_does_not_block_later_clicks(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("rightclick", tid, "--selector", "#plain")
        assert rc == 0, got
        clicked, rc = jcli("click", tid, "--selector", "#modtarget")
        assert rc == 0, clicked
        assert value(jcli, tid, "document.getElementById('modres').textContent") == \
            "false,false,false,false"


def test_click_modifiers_reach_the_event(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#modtarget", "--modifiers", "Shift")
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('modres').textContent") == \
            "true,false,false,false"
        got, rc = jcli("click", tid, "--selector", "#modtarget", "--modifiers", "Mod")
        assert rc == 0, got
        want = "false,true,false,false" if sys.platform == "darwin" else "false,false,true,false"
        assert value(jcli, tid, "document.getElementById('modres').textContent") == want
        got, rc = jcli("click", tid, "--selector", "#modtarget", "--modifiers", "Shift,Mod")
        assert rc == 0, got
        want = "true,true,false,false" if sys.platform == "darwin" else "true,false,true,false"
        assert value(jcli, tid, "document.getElementById('modres').textContent") == want
        got, rc = jcli("click", tid, "--selector", "#modtarget", "--modifiers", "Bogus")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got


def test_dblclick_and_rightclick_report_dialogs_at_points_and_json(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("dblclick", tid, "--selector", "#alertcell")
        assert rc == 0, got
        assert got["dialog"][0]["type"] == "alert" and got["dialog"][0]["message"] == "dbl"
        got, rc = jcli("rightclick", tid, "--selector", "#alertctx")
        assert rc == 0, got
        assert got["dialog"][0]["type"] == "alert" and got["dialog"][0]["message"] == "ctx"
        got, rc = jcli("dblclick", tid, "--at", "100,100")
        assert rc == 0, got
        assert got["at"] == {"x": 100, "y": 100} and got["matched"] == 1
        got, rc = jcli("rightclick", tid, "--at", "100,100")
        assert rc == 0, got
        assert got["at"] == {"x": 100, "y": 100} and got["matched"] == 1


# --- scroll ---------------------------------------------------------------------------
def test_scroll_page_default_by_and_to(jcli, cli, page):
    with page("/act_scroll.html") as tid:
        vh = value(jcli, tid, "innerHeight")
        got, rc = jcli("scroll", tid)
        assert rc == 0 and got["ok"] is True, got
        assert got["element"] == "page"
        assert abs(got["scrolled"]["y"] - vh) <= 2, got
        assert got["position"]["y"] == got["scrolled"]["y"]
        assert got["atEnd"] is False
        got, rc = jcli("scroll", tid, "--to", "bottom", "--timeout", "5s")
        assert rc == 0, got
        maxy = value(jcli, tid, "document.scrollingElement.scrollHeight - "
                                "document.scrollingElement.clientHeight")
        assert got["atEnd"] is True and abs(got["position"]["y"] - maxy) <= 1, got
        assert got["scrolled"]["y"] > 0
        got, rc = jcli("scroll", tid, "--by", "500")
        assert rc == 0 and got["scrolled"] == {"x": 0, "y": 0}, got
        assert got["atEnd"] is True
        assert "nothing moved" in cli("scroll", tid, "--by", "500", check=True).stdout
        got, rc = jcli("scroll", tid, "--to", "top", "--timeout", "5s")
        assert rc == 0 and got["position"]["y"] == 0, got
        assert got["scrolled"]["y"] < 0 and got["atEnd"] is False


def test_scroll_inside_an_element(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--selector", "#inner")
        assert rc == 0, got
        assert "inner" in got["element"]
        assert 170 <= got["scrolled"]["y"] <= 190, got
        assert got["position"]["y"] == got["scrolled"]["y"] and not got["atEnd"]
        got, rc = jcli("scroll", tid, "--selector", "#inner", "--by", "300")
        assert rc == 0 and abs(got["scrolled"]["y"] - 300) <= 2, got
        got, rc = jcli("scroll", tid, "--selector", "#inner", "--to", "bottom")
        assert rc == 0 and got["atEnd"] is True, got
        maxy = value(jcli, tid, "document.getElementById('inner').scrollHeight - "
                                "document.getElementById('inner').clientHeight")
        assert abs(got["position"]["y"] - maxy) <= 1


def test_scroll_into_brings_an_element_into_view(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--selector", "#pmark", "--into")
        assert rc == 0, got
        assert got["element"] == "page" and got["scrolled"]["y"] > 0
        top, bottom = value(jcli, tid, "(() => { const r = document.getElementById('pmark')"
                                       ".getBoundingClientRect(); return [r.top, r.bottom] })()")
        assert top >= 0 and bottom <= value(jcli, tid, "innerHeight")
        got, rc = jcli("scroll", tid, "--text", "Inner Target", "--into")
        assert rc == 0, got
        assert "inner" in got["element"] and got["scrolled"]["y"] > 0
        assert value(jcli, tid, "document.getElementById('inner').scrollTop") > 0


def test_scroll_until_text_finds_row_500_in_a_10000_row_virtual_list(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--selector", "#vlist", "--until-text", "Row 500",
                       "--timeout", "10s")
        assert rc == 0 and got["found"] is True, got
        assert "vlist" in got["element"]
        assert got["scrolled"]["y"] > 1000 and not got["atEnd"], got
        assert value(jcli, tid, "window.__rendered.includes(500)") is True
        assert value(jcli, tid, "document.querySelectorAll('#vlist .vrow').length") <= 20
        visible = value(jcli, tid, "(() => { const v = document.getElementById('vlist')"
                                   ".getBoundingClientRect(); return [...document.querySelectorAll("
                                   "'#vlist .vrow')].some(e => e.textContent === 'Row 500' && "
                                   "e.getBoundingClientRect().top >= v.top && "
                                   "e.getBoundingClientRect().bottom <= v.bottom) })()")
        assert visible is True


def test_scroll_until_text_keeps_an_infinite_feed_loading(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--selector", "#feed", "--until-text", "Feed Item 45",
                       "--timeout", "8s")
        assert rc == 0 and got["found"] is True, got
        assert "feed" in got["element"] and got["position"]["y"] > 0
        assert value(jcli, tid, "document.querySelectorAll('#feed .frow').length") > 20


def test_scroll_until_text_missing_fails(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--until-text", "No Such Text", "--timeout", "800ms")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] in ("timeout", "not-found"), got
        assert "No Such Text" in got["error"]["message"]


def test_scroll_waits_for_smooth_scrolling_to_settle(jcli, page):
    with page("/act_scroll_smooth.html") as tid:
        maxy = value(jcli, tid, "document.scrollingElement.scrollHeight - "
                                "document.scrollingElement.clientHeight")
        got, rc = jcli("scroll", tid, "--to", "bottom", "--timeout", "5s")
        assert rc == 0, got
        assert got["atEnd"] is True and abs(got["position"]["y"] - maxy) <= 2, got
        got, rc = jcli("scroll", tid, "--to", "top", "--timeout", "5s")
        assert rc == 0 and got["position"]["y"] == 0, got
        got, rc = jcli("scroll", tid, "--selector", "#target", "--into", "--timeout", "5s")
        assert rc == 0, got
        assert got["element"] == "page" and got["scrolled"]["y"] > 0
        top, bottom = value(jcli, tid, "(() => { const r = document.getElementById('target')"
                                       ".getBoundingClientRect(); return [r.top, r.bottom] })()")
        assert top >= 0 and bottom <= value(jcli, tid, "innerHeight")


def test_scroll_a_horizontal_scroller(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("scroll", tid, "--selector", "#hscroll", "--by", "400,0")
        assert rc == 0, got
        assert "hscroll" in got["element"]
        assert abs(got["scrolled"]["x"] - 400) <= 2 and got["position"]["y"] == 0, got
        assert got["atEnd"] is False
        got, rc = jcli("scroll", tid, "--selector", "#hscroll", "--to", "bottom")
        assert rc == 0 and got["atEnd"] is True, got
        maxx = value(jcli, tid, "document.getElementById('hscroll').scrollWidth - "
                                "document.getElementById('hscroll').clientWidth")
        assert abs(got["position"]["x"] - maxx) <= 1


# --- drag ---------------------------------------------------------------------------
def test_drag_reorders_a_pointer_sortable_list(jcli, page):
    with page("/act_drag.html") as tid:
        got, rc = jcli("drag", tid, "--selector", ".sitem[data-id=a]",
                       "--to-selector", ".sitem[data-id=c]")
        assert rc == 0, got
        assert got["native"] is False and got["matched"] == 1
        assert value(jcli, tid, "document.getElementById('order').textContent") == "b,c,a"
        assert value(jcli, tid, "window.__down") is False


def test_drag_native_html5_dnd_carries_data_transfer_data(jcli, page):
    with page("/act_drag.html") as tid:
        got, rc = jcli("drag", tid, "--selector", "#dragsrc",
                       "--to-role", "button", "--to-name", "Drop Zone")
        assert rc == 0, got
        assert got["native"] is True
        assert value(jcli, tid, "document.getElementById('dropres').textContent") == "payload-42"
        log = value(jcli, tid, "window.__dndlog")
        assert "dragstart" in log and "drop:payload-42" in log
        assert value(jcli, tid, "window.__down") is False
        clicked, rc = jcli("click", tid, "--selector", "#dropzone")
        assert rc == 0, clicked


def test_drag_by_moves_a_custom_slider(jcli, page):
    with page("/act_drag.html") as tid:
        got, rc = jcli("drag", tid, "--selector", "#knob", "--by", "120,0", "--steps", "6")
        assert rc == 0, got
        assert got["native"] is False
        val = int(value(jcli, tid, "document.getElementById('slidres').textContent"))
        assert 115 <= val <= 140, val
        assert value(jcli, tid, "window.__down") is False


def test_drag_by_draws_on_a_canvas(jcli, page):
    with page("/act_drag.html") as tid:
        got, rc = jcli("drag", tid, "--selector", "#pad", "--by", "80,40", "--steps", "8")
        assert rc == 0, got
        assert got["native"] is False
        pts = value(jcli, tid, "window.__points")
        assert len(pts) >= 8
        assert abs(pts[0]["x"] - 200) <= 4 and abs(pts[0]["y"] - 100) <= 4, pts[0]
        assert abs(pts[-1]["x"] - 280) <= 4 and abs(pts[-1]["y"] - 140) <= 4, pts[-1]


def test_drag_from_at_to_coordinates(jcli, page):
    with page("/act_drag_at.html") as tid:
        got, rc = jcli("drag", tid, "--at", "40,50", "--to", "140,90", "--steps", "5")
        assert rc == 0, got
        assert got["native"] is False
        assert got["from"] == {"x": 40.0, "y": 50.0} and got["to"] == {"x": 140.0, "y": 90.0}
        mouse = value(jcli, tid, "window.__mouse")
        downs = [m for m in mouse if m["type"] == "mousedown"]
        ups = [m for m in mouse if m["type"] == "mouseup"]
        moves = [m for m in mouse if m["type"] == "mousemove"]
        assert downs == [{"type": "mousedown", "x": 40, "y": 50}]
        assert ups == [{"type": "mouseup", "x": 140, "y": 90}]
        assert len(moves) >= 6
        assert value(jcli, tid, "window.__down") is False


def test_drag_refuses_when_both_ends_cannot_share_the_viewport(jcli, page):
    with page("/act_drag.html") as tid:
        got, rc = jcli("drag", tid, "--selector", "#farsrc", "--to-selector", "#fartgt",
                       "--timeout", "2000")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "bad-args"
        assert "visible" in got["error"]["message"] or "together" in got["error"]["message"]
        assert value(jcli, tid, "window.__down") is False


# --- expand ---------------------------------------------------------------------------
def test_expand_items_below_the_fold(jcli, tab, repros):
    tid = tab(f"{repros}/expand-below-fold.html")
    got, rc = jcli("expand", tid, "--path", "Node Bottom > Child", "--timeout", "3000")
    assert rc == 0, got
    assert value(jcli, tid, "document.title") == "child of Node Bottom"
    assert [s["action"] for s in got["steps"]] == ["expanded", "clicked"]


def test_expand_aria_owns_children(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "Owned Parent > Owned Child")
        assert rc == 0, got
        assert value(jcli, tid, "document.title") == "owned child"
        assert got["steps"][0]["action"] == "expanded" and got["steps"][0]["via"] == "click"
        assert got["steps"][1]["action"] == "clicked"
        assert "owns:true" in value(jcli, tid, "document.getElementById('log').textContent")


def test_expand_clicks_the_toggle_child_of_an_arrow_only_tree(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "ArrowOnly > Arrow Child")
        assert rc == 0, got
        assert got["steps"][0]["action"] == "expanded" and got["steps"][0]["via"] == "toggle"
        assert value(jcli, tid, "document.title") == "arrow child"
        assert "arrow-toggle:true" in value(
            jcli, tid, "document.getElementById('log').textContent")


def test_expand_uses_arrow_right_for_a_keyboard_only_tree(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "KeyOnly > Key Child")
        assert rc == 0, got
        assert got["steps"][0]["action"] == "expanded" and got["steps"][0]["via"] == "key"
        assert value(jcli, tid, "document.title") == "key child"
        assert "key-open" in value(jcli, tid, "document.getElementById('log').textContent")


def test_expand_loads_lazy_children_within_the_timeout(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "LazyParent > Lazy Child", "--timeout", "3000")
        assert rc == 0, got
        assert got["steps"][0]["action"] == "expanded" and got["steps"][0]["via"] == "click"
        assert value(jcli, tid, "document.title") == "lazy child"
        assert "lazy-loaded" in value(jcli, tid, "document.getElementById('log').textContent")


def test_expand_fails_when_an_item_cannot_be_opened(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "DeadParent > Dead Child", "--timeout", "1500")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "not-found"
        assert "DeadParent" in got["error"]["message"] and "did not open" in got["error"]["message"]


def test_expand_exact_name_beats_a_substring(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "Veg")
        assert rc == 0, got
        assert got["steps"][0]["name"] == "Veg"
        assert value(jcli, tid, "document.title") == "short"
        log = value(jcli, tid, "document.getElementById('log').textContent")
        assert "veg-short" in log and "veg-long" not in log


def test_expand_clicks_the_last_segment_once_on_its_own_row(jcli, page):
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("expand", tid, "--path", "CountParent > CountChild")
        assert rc == 0, got
        assert [s["action"] for s in got["steps"]] == ["expanded", "clicked"]
        assert value(jcli, tid, "window.__count") == 1
        assert value(jcli, tid, "document.title") == "count 1"


def test_expand_scrolls_a_virtual_tree_to_the_wanted_item(jcli, page):
    with page("/act_expand_virtual.html") as tid:
        got, rc = jcli("expand", tid, "--path", "VRow 150", "--timeout", "8s")
        assert rc == 0, got
        assert got["steps"][0]["name"] == "VRow 150"
        assert value(jcli, tid, "document.getElementById('res').textContent") == "clicked 150"
        assert value(jcli, tid, "document.getElementById('vtree').scrollTop") > 0


def test_expand_flat_siblings_scope_stops_at_the_same_level(jcli, tab, repros):
    tid = tab(f"{repros}/trees-flat-and-nested.html")
    got, rc = jcli("expand", tid, "--path", "Vegetables > Other", "--timeout", "800ms")
    assert rc == 1 and got["error"]["kind"] == "not-found", got


# --- run steps and --json -------------------------------------------------------------
def test_dblclick_rightclick_and_click_work_as_run_steps(jcli, page):
    with page("/act_dblclick_rightclick.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", "dblclick --selector #cell",
                       "--step", 'eval "document.querySelector(\'#cellinput\') !== null"',
                       "--step", "rightclick --selector #ctxarea",
                       "--step", "click --selector #paste",
                       "--step", 'eval "document.getElementById(\'res\').textContent"',
                       timeout=90)
        assert rc == 0, got
        r = got["results"]
        assert r[0]["result"]["ok"] is True
        assert r[1]["result"] is True
        assert r[2]["result"]["ok"] is True
        assert r[4]["result"] == "pasted"


def test_scroll_drag_and_expand_work_as_run_steps(jcli, page):
    with page("/act_scroll.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", "scroll --by 200",
                       "--step", 'eval "document.documentElement.scrollTop > 0"', timeout=90)
        assert rc == 0 and got["results"][0]["result"]["ok"] is True, got
        assert got["results"][1]["result"] is True
    with page("/act_drag.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", "drag --selector #dragsrc --to-selector #dropzone",
                       "--step", 'eval "document.getElementById(\'dropres\').textContent"',
                       timeout=90)
        assert rc == 0, got
        assert got["results"][0]["result"]["native"] is True
        assert got["results"][1]["result"] == "payload-42"
    with page("/act_expand_structural.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", 'expand --path "Owned Parent > Owned Child"',
                       "--step", 'eval "document.title"', timeout=90)
        assert rc == 0, got
        assert got["results"][1]["result"] == "owned child"


# --- review findings -------------------------------------------------------
def test_expand_does_not_touch_a_branch_again_while_it_loads(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, """document.body.innerHTML = `<ul role=tree><li role=treeitem id=p aria-expanded=false>
            <span class=arrow role=button>+</span><span>Slow</span></li></ul>`;
          window.clicks = 0; const p = document.getElementById('p');
          p.onclick = () => { if (++clicks > 1) { p.remove(); return; }   // a second one spoils it
            p.setAttribute('aria-busy', 'true');
            setTimeout(() => { p.removeAttribute('aria-busy'); p.setAttribute('aria-expanded', 'true');
              p.insertAdjacentHTML('beforeend', '<ul role=group><li role=treeitem id=c>Leaf</li></ul>');
              document.getElementById('c').onclick = e => { e.stopPropagation(); document.title = 'leaf'; };
            }, 2500); }; 1""")
        got, rc = jcli("expand", tid, "--path", "Slow > Leaf", "--timeout", "8s")
        assert rc == 0 and got["steps"][0]["via"] == "click", got
        assert value(jcli, tid, "document.title + clicks") == "leaf1"


@pytest.mark.parametrize("cmd,event", [("dblclick", "dblclick"), ("rightclick", "contextmenu")])
def test_dblclick_and_rightclick_never_land_on_what_slides_over(jcli, page, cmd, event):
    with page("/empty.html") as tid:
        jcli("eval", tid, """document.body.innerHTML = `
          <button id=t style="position:absolute;left:50px;top:50px;width:100px;height:40px">Target</button>
          <button id=m style="position:absolute;left:400px;top:50px;width:100px;height:40px">Mover</button>`;
          window.log = []; const $ = id => document.getElementById(id);
          for (const e of ['mousedown', 'dblclick', 'contextmenu'])
            for (const id of ['t', 'm']) $(id).addEventListener(e, () => log.push(id + ':' + e));
          $('t').addEventListener('mousemove', () => {
            $('m').style.left = '50px'; setTimeout(() => { $('m').style.left = '400px'; }, 400); }, {once: true}); 1""")
        got, rc = jcli(cmd, tid, "--selector", "#t")
        assert rc == 0, got
        log = value(jcli, tid, "log")
        assert f"t:{event}" in log and not [e for e in log if e.startswith("m:")], log


def test_by_takes_negative_values_also_in_run(jcli, page):
    with page("/act_scroll.html") as tid:
        jcli("scroll", tid, "--to", "bottom")
        got, rc = jcli("scroll", tid, "--by", "-10,-120")
        assert rc == 0 and got["scrolled"]["y"] == -120, got
        got, rc = jcli("run", "--target", tid, "--step", "scroll --by -0,-80")
        assert rc == 0 and got["results"][0]["result"]["scrolled"]["y"] == -80, got


def test_at_end_is_about_the_scrolled_axis(jcli, page):
    with page("/act_scroll.html") as tid:
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--to", "bottom")
        assert got["position"] == {"x": 0, "y": 2800} and got["atEnd"] is True, got
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--by", "100,0")
        assert got["position"]["x"] == 100 and got["atEnd"] is False, got
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--by", "5000,0")
        assert got["position"]["x"] == 1700 and got["atEnd"] is True, got
        # both ways: about the way down, as without a direction
        got, _ = jcli("scroll", tid, "--selector", "#wide2d", "--by", "-100,-100")
        assert got["position"] == {"x": 1600, "y": 2700} and got["atEnd"] is False, got


# --- a page that works in its click handler ----------------------------------------
@pytest.mark.parametrize("args", [["--selector", "#slow"], ["--selector", "#slowdown"], ["--at", "point"]])
def test_a_timeout_after_the_press_says_the_click_was_delivered(jcli, page, args):
    with page("/act_slow_click.html") as tid:
        if args == ["--at", "point"]:
            x, y = value(jcli, tid, "(r => [r.x + r.width / 2, r.y + r.height / 2])"
                                    "(document.getElementById('slow').getBoundingClientRect())")
            args = ["--at", f"{x},{y}"]
        got, rc = jcli("click", tid, *args, "--timeout", "1500ms")
        assert rc == 1 and got["error"]["kind"] == "timeout" and got["delivered"] is True, got
        assert "the click was sent" in got["error"]["message"]
        assert "check the page before you repeat it" in got["error"]["message"]
        time.sleep(4)
        assert value(jcli, tid, "window.n") == 1
        assert value(jcli, tid, "window.buttonsDown") == 0      # mousedown +1, mouseup -1


def test_a_timeout_before_the_press_does_not_say_delivered(jcli, page):
    with page("/act_slow_click.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#none", "--timeout", "500ms")
        assert rc == 1 and "delivered" not in got and "was sent" not in got["error"]["message"], got


@pytest.mark.parametrize("cmd", [
    ["fill-form", "--set", "#q=x", "--submit", "#slow", "--timeout", "1500ms"],
    ["expand", "--path", "Branch", "--timeout", "1500ms"],
    ["drag", "--selector", "#card", "--by", "150,20", "--timeout", "1500ms"],
], ids=lambda c: c[0])
def test_every_command_that_presses_says_delivered(jcli, page, cmd):
    with page("/act_slow_click.html") as tid:
        got, rc = jcli(cmd[0], tid, *cmd[1:])
        assert rc == 1 and got["error"]["kind"] == "timeout" and got.get("delivered") is True, got
        assert "before you repeat it" in got["error"]["message"], got
        # whether the form went out is not known, so do not say that it did not
        assert "not submitted" not in got["error"]["message"] and got.get("submitted") is not False, got
        time.sleep(4)
        assert value(jcli, tid, "window.n") == 1
        assert value(jcli, tid, "window.buttonsDown") == 0
