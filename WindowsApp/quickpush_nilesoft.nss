// QuickPush for Nilesoft Shell: right-click files/folders -> QuickPush -> pick the device.
// Installed to C:\Program Files\Nilesoft Shell\imports\quickpush.nss by install_nilesoft_menu.ps1.
// Each entry runs once with every selected path (invoke="single" + @sel(true) = quoted, space-separated).
// Route is picked by the daemon: USB cable, else QuickPush over Tailscale, else Taildrop.

menu(type='file|dir' mode=mode.multiple where=sel.count>0 title='QuickPush' sep=sep.bottom
	image='<svg viewBox="23 23 62 62"><path d="M54,27 A27,27 0 1,1 27,54" fill="none" stroke="#FFD700" stroke-width="6.3" stroke-linecap="round"/><path d="M54,67 L54,41 M43.5,51.5 L54,41 L64.5,51.5" fill="none" stroke="#FFD700" stroke-width="7.5" stroke-linecap="round" stroke-linejoin="round"/></svg>')
{
	item(
		title='S23'
		mode=mode.multiple
		invoke="single"
		image='<svg fill="none" viewBox="0 0 16 16"><path fill="@image.color1" d="M4.5 1h7A1.5 1.5 0 0 1 13 2.5v11a1.5 1.5 0 0 1-1.5 1.5h-7A1.5 1.5 0 0 1 3 13.5v-11A1.5 1.5 0 0 1 4.5 1zm0 1a.5.5 0 0 0-.5.5v11a.5.5 0 0 0 .5.5h7a.5.5 0 0 0 .5-.5v-11a.5.5 0 0 0-.5-.5h-7z"/><path fill="@image.color2" d="M7 12.5h2v1H7z"/></svg>'
		cmd='{{PYTHONW}}'
		args='"{{DAEMON}}" --send --target s23 @sel(true)'
	)
	item(
		title='Tab S8'
		mode=mode.multiple
		invoke="single"
		image='<svg fill="none" viewBox="0 0 16 16"><path fill="@image.color1" d="M2.5 2h11A1.5 1.5 0 0 1 15 3.5v9A1.5 1.5 0 0 1 13.5 14h-11A1.5 1.5 0 0 1 1 12.5v-9A1.5 1.5 0 0 1 2.5 2zm0 1a.5.5 0 0 0-.5.5v9a.5.5 0 0 0 .5.5h11a.5.5 0 0 0 .5-.5v-9a.5.5 0 0 0-.5-.5h-11z"/><path fill="@image.color2" d="M7 11.5h2v1H7z"/></svg>'
		cmd='{{PYTHONW}}'
		args='"{{DAEMON}}" --send --target tabs8 @sel(true)'
	)
	separator
	item(
		title='S23 + Tab S8'
		mode=mode.multiple
		invoke="single"
		image='<svg fill="none" viewBox="0 0 16 16"><path fill="@image.color1" d="M1.5 4h7A1.5 1.5 0 0 1 10 5.5v6A1.5 1.5 0 0 1 8.5 13h-7A1.5 1.5 0 0 1 0 11.5v-6A1.5 1.5 0 0 1 1.5 4zm0 1a.5.5 0 0 0-.5.5v6a.5.5 0 0 0 .5.5h7a.5.5 0 0 0 .5-.5v-6a.5.5 0 0 0-.5-.5h-7z"/><path fill="@image.color2" d="M12 2h2.5A1.5 1.5 0 0 1 16 3.5v9a1.5 1.5 0 0 1-1.5 1.5H12a1.5 1.5 0 0 1-1.5-1.5v-9A1.5 1.5 0 0 1 12 2zm0 1a.5.5 0 0 0-.5.5v9a.5.5 0 0 0 .5.5h2.5a.5.5 0 0 0 .5-.5v-9a.5.5 0 0 0-.5-.5H12z"/></svg>'
		cmd='{{PYTHONW}}'
		args='"{{DAEMON}}" --send --target both @sel(true)'
	)
}
