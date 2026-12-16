if not _CivMcpFast or _CivMcpFast.session ~= expectedSession or me ~= expectedPlayer then
    row("stop","stale_game")
elseif gameOver() ~= "" then row("stop",gameOver())
elseif cinematic() and showing("NaturalDisasterPopup") then row("report",turn)
elseif cinematic() then row("wait",turn)
elseif session() then row("stop","diplomacy")
elseif congress() then row("stop","world_congress")
elseif turn < expectedTurn or turn > expectedTurn+1 then row("stop","unexpected_turn")
elseif turn == expectedTurn+1 and active() and not _CivMcpFast.onBegin then row("active",turn)
elseif turn == expectedTurn and active() and hasBlock() then row("stop","turn_blocked")
else row("wait",turn) end
