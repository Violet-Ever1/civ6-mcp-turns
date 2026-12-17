"""Game-side fair-play and wire tests. No real game connection."""

import asyncio
import re

import pytest
from lupa import lua51
from test_fast_turns import state

from civ_mcp import tuner_client
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.turns.orders import end_code, order_code, poll_code, validate, verify
from civ_mcp.turns.plan import Command, Task
from civ_mcp.turns.state import script, snapshot_chunks
from civ_mcp.turns.wire import Channel, Timing, frame


def test_lua51_compilation_of_all_chunks():
    runtime = lua51.LuaRuntime()
    s = state()
    orders = order_code(s, [Command(id="hold", unit_id=65537, action="skip")])
    for body in [
        *snapshot_chunks("abc"),
        *snapshot_chunks("abc", split=True),
        orders,
        end_code(s),
        poll_code(s),
    ]:
        runtime.compile(frame(body, "PREFIX:"))
        for forbidden in (
            "FinishMoves",
            ":SetDamage",
            ":SetPromotion",
            "SetResearchingTech",
            "NotificationManager.Dismiss",
            "SetHide(",
            "DEBUG_",
            "GameCore",
            "ExecuteLua",
            "RevealAll",
            "SetProperty(",
            "SetVisibility",
        ):
            assert forbidden not in body


def test_visibility_is_checked_before_plot_and_before_contact():
    # A hidden plot, stealth unit, invisible resource or lookup of an unmet
    # leader will fail the test at the moment of access, even if not printed.
    rules = r"""
    local rows={}
    function emit(x) table.insert(rows,x) end
    local nonce="test"
    local prior=""
    local function zero() return 0 end
    local function no() return false end
    local function yes() return true end
    Game={GetLocalPlayer=zero,GetCurrentGameTurn=zero}
    GameConfiguration={IsAnyMultiplayer=no}
    local function trap() error("out of view") end
    local fogged=setmetatable({}, {__index=trap})
    local visibleUnit={
      IsDelayedDeath=no,GetOwner=function() return 1 end,
      GetType=zero,GetID=function()return 77 end,GetDamage=zero,GetMaxDamage=function()return 100 end}
    PlayersVisibility={[0]={
       IsVisible=function(self,x,y) return x==1 and y==0 end,
       IsUnitVisible=function(self,unit) return unit==visibleUnit end}}
    Players={[0]={GetTechs=no,GetCulture=no,
        GetResources=function()return {IsResourceVisible=no}end,
        GetDiplomacy=function()return {IsAtWarWith=yes,HasMet=no}end},
        [1]=fogged}
    GameInfo={Terrains={[0]={TerrainType="TERRAIN_GRASS"}},Units={[0]={UnitType="UNIT_TEST",Combat=15}},
        Resources=fogged}
    PlayerConfigurations=fogged
    Map={
       GetGridSize=function()return 2,2 end,
       GetPlot=function(x,y)
          if x~=1 or y~=0 then trap() end
          return {GetIndex=function()return 1 end, GetImprovementType=function()return -1 end,
             GetFeatureType=function()return -1 end,GetResourceType=zero,GetTerrainType=zero,
             GetOwner=zero,GetRouteType=zero,IsWater=no,IsImpassable=no,GetMovementCost=zero,
             IsRiver=no,GetYield=zero}
       end,
       GetUnitsAt=function(x,y)
          if x~=1 or y~=0 then trap() end
          return {Units=function() local i=0 return function()
             i=i+1
             return ({fogged,visibleUnit})[i]
          end end}
       end}
    _CivMcpFast={}
    """
    snap = script("snapshot")
    contacts = snap.split("-- @section visible_map")[1]
    dip = snap.split("-- @section diplomacy")[1].split("-- @section")[0]
    body = rules + script("common") + dip + contacts + "\nreturn table.concat(rows,';')"
    rows = lua51.LuaRuntime().execute(body)
    assert (
        "tile|1|1|0" in rows and "contact|1|77" in rows and "map|test|false|1" in rows
    )
    assert "diplo" not in rows and "RESOURCE_" not in rows


@pytest.mark.parametrize(
    ("setup", "target", "scheduled", "response"),
    [
        ("", 4, True, "sent|go|3|0"),
        ("reachable={4,2,3};actual=path", 4, False, "sent|go|4|0"),
        ("friend=2;reachable={3}", 4, True, "sent|go|3|0"),
        ("friend=3;actual={1,2}", 4, True, "sent|go|2|0"),
        ("", 4, False, "reject|go|out_of_reach"),
        # One move left, adjacent goal unreachable. Do not step sideways,
        # spend the movement, or claim we know why the goal is unreachable.
        ("path={1,2};reachable={0,1,8}", 2, True, "reject|go|no_reachable_progress"),
        ("path={1,2};reachable={0};enemy=2", 2, True, "reject|go|occupied"),
        ("friend=4", 4, True, "reject|go|stacking"),
        ("friend=2;reachable={2}", 4, True, "reject|go|stacking"),
        ("border=2", 4, True, "reject|go|unsafe_border"),
        ("fog=4", 4, True, "reject|go|not_visible"),
        ("fog=2", 4, True, "reject|go|path_in_fog"),
        ("path={1,2}", 4, True, "reject|go|no_path"),
        ("reachable=nil", 4, True, "reject|go|reachability_unavailable"),
        ("actual={1,2}", 4, True, "reject|go|path_changed"),
        ("actual={1,9,3};fog=9", 4, True, "reject|go|path_in_fog"),
        ("actual={1,9,3};enemy=9", 4, True, "reject|go|occupied"),
        ("actual={1,9,3}", 4, True, "reject|go|route_unconfirmed"),
        ("legal=false", 4, True, "reject|go|illegal_unit_order"),
    ],
)
def test_route_preflight_and_actual_request(setup, target, scheduled, response):
    # Exercise the generated InGame code with a synthetic UI. Hidden plot or
    # contact access, non-move requests and unauthorized extra calls all fail.
    ui = """
    local path,reachable,actual={1,2,3,4},{2,3},{1,2,3}
    local fog,enemy,friend,border
    local legal=true
    local calls,sent,reply=0,0,nil
    local function emit(s) assert(not reply);reply=s end
    local function no() return false end
    local function yes() return true end
    local function zero() return 0 end
    local function one() return 1 end
    local function idx(x,y) return x+8*y end
    local function trap() error("private or unauthorized") end
    local hidden=setmetatable({}, {__index=trap})
    local unit={GetX=one,GetY=zero,GetMovesRemaining=one,IsReadyToMove=yes,
        GetID=function()return 65537 end,IsDelayedDeath=no,GetType=zero}
    _CivMcpFast={session="alpha"}
    GameConfiguration={IsAnyMultiplayer=no}
    Game={GetCurrentGameTurn=function()return 10 end,GetLocalPlayer=zero,GetWinningTeam=no}
    GameInfo={Units={[0]={FormationClass="TEST"}}}
    PlayersVisibility={[0]={
        IsVisible=function(self,x,y) return idx(x,y)~=fog end,
        IsUnitVisible=function(self,u) return u~=hidden end}}
    Players={[0]={GetTechs=no,GetCulture=no,GetResources=no,IsAlive=yes,
        GetDiplomacy=function()return {IsAtWarWith=yes}end,
        IsTurnActive=yes,IsTurnActiveComplete=yes}}
    ContextPtr={LookUpControl=no}
    UI={IsProcessingMessages=no,HasSentTurnComplete=no,RequestAction=trap}
    Map={
        GetGridSize=function()return 8,2 end,
        GetPlot=function(x,y)
            local p=idx(x,y)
            assert(p~=fog)
            return {GetIndex=function()return p end,IsCity=no,
                GetOwner=p==border and one or zero}
        end,
        GetUnitsAt=function(x,y)
            local p=idx(x,y)
            assert(p~=fog)
            local units={hidden}
            if p==friend then table.insert(units,{GetOwner=zero,GetType=zero}) end
            if p==enemy then table.insert(units,{GetOwner=one}) end
            return {Units=function()
                local i=0
                return function() i=i+1;return units[i] end
            end}
        end}
    UnitOperationTypes={MOVE_TO=1,PARAM_X="x",PARAM_Y="y"}
    UnitManager={
        GetUnit=function()return unit end,
        GetMoveToPath=function(u,dest)
            calls=calls+1
            if calls==1 then return path end
            assert(calls==2)
            return actual
        end,
        GetReachableMovement=function()return reachable end,
        CanStartOperation=function(u,op,_,params)
            assert(u==unit and op==1 and idx(params.x,params.y)==actual[#actual])
            return legal
        end,
        RequestOperation=function(u,op,params)
            assert(u==unit and legal and op==1 and sent==0)
            assert(idx(params.x,params.y)==actual[#actual])
            sent=sent+1
        end}
    """
    command = Task if scheduled else Command
    go = command(id="go", action="move", unit_id=65537, x=target, y=0)
    body = ui + setup + "\nlocal function issue()\n" + order_code(state(), [go])
    body += "\nend\nissue()\nreturn reply,sent"
    assert lua51.LuaRuntime(unpack_returned_tuples=True).execute(body) == (
        response,
        int(response.startswith("sent|")),
    )


def test_move_checks_visible_endpoint_and_rejects_noop():
    before, after = state(), state()
    go = Task(id="go", action="move", unit_id=65537, x=2, y=0)
    assert validate(before, [go.model_copy(update={"x": 1})]) == "go:already_there"
    after.records["unit"][0]["x"] = 2
    assert not verify(go, before, after, {})
    sent = {"go": (2, 0)}
    assert verify(go, before, after, sent)
    tile = before.tiles.pop(2)
    assert not verify(go, before, after, sent)
    before.tiles[2] = tile
    after.tiles.pop(2)
    assert not verify(go, before, after, sent)


def test_ui_says_can_end_but_blocking_notification_wins():
    body = (
        """
    local rows={}
    function emit(s) table.insert(rows,s) end
    local function yes() return true end
    local function no() return false end
    local function zero() return 0 end
    local expectedPlayer,expectedSession,expectedTurn=0,"alpha",10
    _CivMcpFast={session="alpha"}
    GameConfiguration={IsAnyMultiplayer=no}
    Map={GetGridSize=function()return 4,4 end}
    Game={GetCurrentGameTurn=function()return 10 end,GetLocalPlayer=zero,GetWinningTeam=function()return nil end}
    PlayersVisibility={[0]={}}
    Players={[0]={GetTechs=no,GetCulture=no,GetResources=no,GetDiplomacy=no,IsAlive=yes,
        IsTurnActive=yes,IsTurnActiveComplete=yes}}
    ContextPtr={LookUpControl=no}
    UI={CanEndTurn=yes,IsProcessingMessages=no,HasSentTurnComplete=no, RequestAction=function()error("unsafe end turn")end}
    NotificationManager={GetFirstEndTurnBlocking=function()return 11 end}
    EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
    local function check()
    """
        + script("common")
        + script("end")
        + "\nend\ncheck()\nreturn rows[1]"
    )
    assert lua51.LuaRuntime().execute(body) == "blocked|turn_blocked"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("", "closed"),
        ("Controls.Close.IsDisabled=yes", "unavailable"),
        ("Controls.Close.IsHidden=yes", "unavailable"),
        ("ContextPtr.IsHidden=yes", "gone"),
        ("expectedTurn=6", "unavailable"),
        ("expectedPlayer=2", "unavailable"),
        ("GameConfiguration.IsAnyMultiplayer=yes", "unavailable"),
        ("InterfaceModeTypes.CINEMATIC=3", "unavailable"),
    ],
)
def test_report_handler_only_closes_an_enabled_info_screen(change, expected):
    code = (
        """
    local answer
    function emit(s) answer=s end
    local function yes() return true end
    local function no() return false end
    local function zero() return 0 end
    local expectedTurn,expectedPlayer=9,0
    ContextPtr={IsHidden=no}
    Game={GetLocalPlayer=zero,GetCurrentGameTurn=function() return 10 end}
    GameConfiguration={IsAnyMultiplayer=no}
    UI={GetInterfaceMode=zero}
    InterfaceModeTypes={CINEMATIC=0}
    Controls={Close={IsHidden=no,IsDisabled=no}}
    local count=0
    function OnClose() count=count+1 end
    """
        + change
        + "\nlocal function test()\n"
        + script("report")
        + "end\ntest()\nreturn answer,count"
    )
    assert lua51.LuaRuntime(unpack_returned_tuples=True).execute(code) == (
        expected,
        int(expected == "closed"),
    )


class Writer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "mode", ["ok", "incomplete", "wrong_seq", "lua", "broken", "cancel", "timeout"]
)
def test_frame_reassembly_and_no_automatic_retry(mode, monkeypatch):
    async def go():
        conn = GameConnection()
        conn.ingame_index = 11
        conn._reader = asyncio.StreamReader()
        conn._writer = writer = Writer()
        sent = []

        async def send(w, tag, body):
            sent.append(body)
            token = re.search('local prefix="([^"]+)"', body)[1]

            def feed(line):
                data = ("O\x00InGame: " + line + "\x00").encode()
                conn._reader.feed_data(
                    tuner_client.struct.pack(tuner_client.HEADER_FMT, len(data), 3)
                    + data
                )

            feed("---END---")
            feed("other:1:ignore")
            feed(token + "1:city|成都")
            if mode == "wrong_seq":
                feed(token + "3:oops")
            if mode == "lua":
                feed(token + "error:failed")
            if mode == "broken":
                conn._reader.feed_eof()
            elif mode == "cancel":
                raise asyncio.CancelledError
            elif mode != "timeout":
                feed(token + ("end:2:3" if mode == "incomplete" else "end:1:3"))

        monkeypatch.setattr(tuner_client, "send_message", send)
        m = Timing()
        ch = Channel(conn, m)
        if mode == "ok":
            assert await ch.request("return") == ["city|成都"]
            assert not writer.closed and m.report()["lua_ms"] == 3
        else:
            cls = {
                "lua": LuaError,
                "broken": EOFError,
                "cancel": asyncio.CancelledError,
                "timeout": TimeoutError,
            }.get(mode, ConnectionError)
            with pytest.raises(cls):
                await ch.request("return", timeout=0.01)
            assert not conn.is_connected and writer.closed
            assert m.report()["lua_ms"] is None
        assert len(sent) == 1

    asyncio.run(go())


@pytest.mark.parametrize(
    "setup,halt",
    [
        ("", False),
        ("wc.IsInSession=yes", True),
        ("Game.GetCurrentTurnSegment=function()return 1 end", True),
        ("Game.GetCurrentTurnSegment=function()return 2 end", True),
        ("NotificationManager.GetFirstEndTurnBlocking=function()return 3 end", True),
        ("ContextPtr.LookUpControl=function()return {IsHidden=no} end", True),
    ],
)
def test_countdown_zero_is_distinct_from_congress_in_progress(setup, halt):
    lua = """
    local function zero()return 0 end
    local function no()return false end
    local function yes()return true end
    local wc={IsInSession=no,GetMeetingStatus=function()return {TurnsLeft=0} end,GetResolutions=function()return {1,2} end}
    Game={GetCurrentGameTurn=zero,GetLocalPlayer=zero,GetCurrentTurnSegment=zero,GetWorldCongress=function()return wc end}
    GameConfiguration={IsAnyMultiplayer=no}
    Map={GetGridSize=function()return 4,4 end}
    PlayersVisibility={[0]={}}
    Players={[0]={GetTechs=no,GetCulture=no,GetResources=no,GetDiplomacy=no}}
    DB={MakeHash=function(k)return tonumber(k:sub(-1)) end}
    ContextPtr={LookUpControl=no}
    NotificationManager={GetFirstEndTurnBlocking=zero}
    EndTurnBlockingTypes={ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION=3}
    """
    assert (
        lua51.LuaRuntime().execute(
            lua + setup + "\n" + script("common") + "\nreturn congress()"
        )
        is halt
    )


def test_information_popup_routing():
    from types import SimpleNamespace

    conn = SimpleNamespace(
        ingame_index=0,
        lua_states={
            2: "NaturalDisasterPopup",
            3: "WonderBuiltPopup",
            4: "NaturalWonderPopup",
            6: "ProjectBuiltPopup",
        },
    )
    ch = Channel(conn, Timing())
    assert ch.target() == 0
    assert ch.target(True) == 2
    assert ch.target("wonder") == 3
    assert ch.target("natural") == 4
    assert ch.target("project") == 6
    for name, i in (("natural", 4), ("project", 6)):
        conn.lua_states[7] = conn.lua_states[i]
        with pytest.raises(ConnectionError):
            ch.target(name)
        del conn.lua_states[7], conn.lua_states[i]
        with pytest.raises(ConnectionError):
            ch.target(name)
    with pytest.raises(ValueError):
        ch.target("NaturalWonderPopup")
    conn.lua_states[5] = "WonderBuiltPopup"
    with pytest.raises(ConnectionError):
        ch.target("wonder")
    del conn.lua_states[3], conn.lua_states[5]
    with pytest.raises(ConnectionError):
        ch.target("wonder")


@pytest.mark.parametrize(
    ("visible", "expected"),
    [
        ("WonderBuiltPopup", "wonder"),
        ("NaturalDisasterPopup", "report"),
        ("NaturalWonderPopup", "natural"),
        ("ProjectBuiltPopup", "project"),
        ("natural+project", "wait"),
        ("wonder+natural", "wait"),
        ("both", "wait"),
        ("unknown", "wait"),
    ],
)
def test_cinematic_must_be_single_known_info_popup(visible, expected):
    code = (
        """
    local _CivMcpFast={session='known'}
    local expectedSession,me,expectedPlayer,turn='known',0,0,10
    local function gameOver() return '' end
    local function cinematic() return true end
    local function showing(popup)
        if visible=='natural+project' then return popup=='NaturalWonderPopup' or popup=='ProjectBuiltPopup' end
        if visible=='wonder+natural' then return popup=='NaturalWonderPopup' or popup=='WonderBuiltPopup' end
        return popup==visible or visible=='both'
    end
    local result
    local function row(key, t) result=key end
    """
        + script("poll")
        + "\nreturn result"
    )
    lua = lua51.LuaRuntime()
    lua.globals().visible = visible
    assert lua.execute(code) == expected


def test_lua_poll_binds_resumed_frames_to_original_end():
    lua = lua51.LuaRuntime()
    s = state()
    lua.execute("""
        _CivMcpFast={session="alpha"}
        now,live,ends=10,true,0
        local function noop() end
        local function yes() return true end
        local function no() return false end
        local function nils() return {Members=function() return function() end end} end
        local p={GetTechs=function() return {GetResearchingTech=function() return 1 end} end,
            GetCulture=function() return {GetProgressingCivic=function() return 1 end} end,
            GetResources=noop,GetDiplomacy=function() return {HasMet=no} end,
            IsTurnActive=function() return live end, IsTurnActiveComplete=yes,IsAlive=yes,
            GetUnits=nils,GetCities=nils}
        Game={GetLocalPlayer=function() return 0 end,GetWinningTeam=function() return -1 end,
              GetCurrentGameTurn=function() return now end}
        Players={[0]=p}
        PlayersVisibility={[0]={}}
        GameConfiguration={IsAnyMultiplayer=no}
        UI={IsProcessingMessages=no,HasSentTurnComplete=no,CanEndTurn=yes,
            RequestAction=function() ends=ends+1 end}
        Map={GetGridSize=function() return 1,1 end}
        ContextPtr={LookUpControl=noop}
        EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
        ActionTypes={ACTION_ENDTURN=1}
        NotificationManager={GetFirstEndTurnBlocking=function() return 0 end,
                             GetList=function() return {} end}
        function emit(line) result=line end
    """)
    lua.execute(end_code(s))
    assert lua.globals().result == "end|10"
    lua.execute("now=11; live=false")
    lua.execute(poll_code(s))
    assert lua.globals().result == "wait|11"
    s.game["turn"] = 11
    lua.execute(poll_code(s, resume=True))
    assert lua.globals().result == "10|wait|11"
    lua.execute("live=true")
    lua.execute(poll_code(s, resume=True))
    assert lua.globals().result == "10|active|11"
    lua.execute('_CivMcpFast.session="different"')
    lua.execute(poll_code(s, resume=True))
    assert lua.globals().result == "stop|stale_game"
    assert lua.globals().ends == 1
