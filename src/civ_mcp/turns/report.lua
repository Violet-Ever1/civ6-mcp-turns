-- This screen has one informational Close action. Invoke its registered UI
-- handler only when it is visible and enabled. Never dismiss a notification.
if ContextPtr:IsHidden() then emit("gone") return end
if GameConfiguration.IsAnyMultiplayer() or Game.GetLocalPlayer()~=expectedPlayer
    or Game.GetCurrentGameTurn()<expectedTurn or Game.GetCurrentGameTurn()>expectedTurn+1
    or UI.GetInterfaceMode()~=InterfaceModeTypes.CINEMATIC
    or not Controls.Close or Controls.Close:IsHidden() or Controls.Close:IsDisabled()
    or type(OnClose)~="function" then emit("unavailable") return end
OnClose()
emit("closed")
