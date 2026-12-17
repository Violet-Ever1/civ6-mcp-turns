if not _CivMcpFast or _CivMcpFast.session ~= expectedSession or me ~= expectedPlayer then
    row("stop","stale_game")
elseif gameOver() ~= "" then row("stop",gameOver())
elseif cinematic() then
    local disaster=showing("NaturalDisasterPopup")
    local built=showing("WonderBuiltPopup")
    local natural=showing("NaturalWonderPopup")
    local project=showing("ProjectBuiltPopup")
    local count=(disaster and 1 or 0)+(built and 1 or 0)+(natural and 1 or 0)+(project and 1 or 0)
    if count~=1 then row("wait",turn)
    elseif disaster then row("report",turn)
    elseif natural then row("natural",turn)
    elseif project then row("project",turn)
    else row("wonder",turn) end
elseif session() then row("stop","diplomacy")
elseif congress() then row("stop","world_congress")
elseif turn < expectedTurn or turn > expectedTurn+1 then row("stop","unexpected_turn")
elseif turn == expectedTurn+1 and active() and not _CivMcpFast.onBegin then row("active",turn)
elseif turn == expectedTurn and active() and hasBlock() then row("stop","turn_blocked")
else row("wait",turn) end
