# Update overview, picker and reminder - zsh only.
# The update_* functions that do the installing are in packages.zsh.
#
# When a terminal opens and updates haven't run for UPDATE_REMINDER_DAYS (default 7), you're
# asked whether to update now or snooze it. A background check, at most once a day, keeps the
# counts in the reminder current. Set UPDATE_REMINDER_OFF=1 (e.g. in ~/.env) to turn it off.

zmodload zsh/datetime
typeset -g UPDATE_REMINDER_DAYS=${UPDATE_REMINDER_DAYS:-7}
typeset -g _update_state=${XDG_STATE_HOME:-$HOME/.local/state}/terminal_config

# A number from a state file (0 if it's missing or garbled)
_update_num () {
	local v
	[[ -r $1 ]] && v=$(<$1)
	v=${v//[^0-9]/}
	print -- ${v:-0}
}

# Show what has updates available and why (version jump, security, what the package is),
# like npm-check. -u then lets you pick what to install; -c reuses a check from the last hour.
# usage: outdated [-u] [-c]
outdated () {
	local pick=0 cached=0 opt
	for opt; do
		case $opt in
			-u) pick=1 ;;
			-c) cached=1 ;;
			-uc|-cu) pick=1 cached=1 ;;
			*) print "usage: outdated [-u] [-c]"; return 1 ;;
		esac
	done
	local checked
	read -r checked _ 2>/dev/null < $_update_state/updates.summary
	if (( cached && EPOCHSECONDS - ${checked:-0} < 3600 )); then
		python3 $_update_checker table
	else
		python3 $_update_checker check || return
	fi
	(( pick )) && _update_pick
	return 0
}

# Pick updates from the last check with fzf, grouped by type (security, major, minor...).
# Everything starts ticked; Space on a section heading ticks or unticks that whole section.
_update_pick () {
	(( $+commands[fzf] )) || { print "fzf isn't installed: run update to install everything"; return 1 }
	local -a lines chosen
	lines=("${(@f)$(python3 $_update_checker pick)}")
	lines=(${lines:#})
	(( $#lines )) || return 0
	chosen=("${(@f)$(print -rl -- $lines | fzf --multi --ansi --reverse --no-sort --height=80% \
		--marker='󰄲 ' --gutter='󰄱' --color='marker:green,gutter:-1' \
		--delimiter=$'\t' --with-nth=3.. \
		--bind "load:select-all,ctrl-a:select-all,ctrl-d:deselect-all" \
		--bind "space:transform:python3 ${(q)_update_checker} toggle {n} {+n}" \
		--bind "tab:transform:python3 ${(q)_update_checker} toggle {n} {+n}" \
		--header 'Space: tick/untick (on a heading: the whole section) · Ctrl-A: all · Ctrl-D: none · Enter: install · Esc: cancel' \
		--preview "python3 ${(q)_update_checker} show {1} {2}" --preview-window=down,4,wrap)}")
	chosen=(${${chosen:#}:#section$'\t'*})
	(( $#chosen )) || { print "Nothing installed"; return 0 }

	# Group the ticked ids by source, and note which sources had everything ticked
	local -A ids total
	local l src
	for l in ${lines:#section$'\t'*}; do (( total[${l%%$'\t'*}]++ )); done
	for l in $chosen; do
		src=${l%%$'\t'*}
		ids[$src]+="${${l#*$'\t'}%%$'\t'*} "
	done

	_update_failed="" _update_ran=0
	local -a sel
	local all id
	if [[ -n ${ids[apt]}${ids[snap]}${ids[debs]} || ${ids[tools]} == *vicinae* ]]; then
		sudo -v || return
		_update_keep_sudo
	fi
	for src in apt debs snap flatpak appimage firmware gnome vicinae brew npm pip pipx node gh shell projects tools; do
		[[ -n ${ids[$src]} ]] || continue
		sel=(${=ids[$src]})
		all=$(( $#sel == total[$src] ))
		case $src in
			apt)      if (( all )); then _update_step "Ubuntu packages (apt)" update_ubuntu
			          else _update_step "Ubuntu packages (apt)" update_ubuntu $sel; fi ;;
			snap)     _update_step "Snaps" update_snaps $sel ;;
			flatpak)  if (( all )); then _update_step "Flatpaks" update_flatpaks
			          else _update_step "Flatpaks" update_flatpaks $sel; fi ;;
			firmware) _update_step -i "Firmware" update_firmware ;;
			brew)     _update_step "Homebrew" update_brew $sel ;;
			npm)      _update_step "npm globals" update_npm_global $sel ;;
			pip)      _update_step "pip packages" update_pip $sel ;;
			node)     _update_step "Node LTS" update_node ;;
			pipx)     if (( all )); then _update_step "pipx apps" pipx upgrade-all
			          else for id in $sel; do _update_step "pipx: $id" pipx upgrade $id; done; fi ;;
			gh)       for id in $sel; do _update_step "gh extension: $id" gh extension upgrade $id; done ;;
			debs)     _update_step "Hand-installed .debs" python3 $_update_checker install debs $sel ;;
			appimage) _update_step "AppImages" python3 $_update_checker install appimage $sel ;;
			gnome)    _update_step "GNOME extensions" update_gnome_extensions $sel ;;
			vicinae)  _update_step "Vicinae extensions" python3 $_update_checker install vicinae $sel ;;
			projects) _update_step "Your projects" python3 $_update_checker install projects $sel ;;
			shell)
				for id in $sel; do
					case $id in
						repo)      _update_step "Terminal config (~)" update_config ;;
						oh-my-zsh) _update_step "oh-my-zsh" zsh $ZSH/tools/upgrade.sh ;;
						*)         _update_step "Plugin: ${id:t}" git -C ~ submodule update --init --remote --merge $id ;;
					esac
				done ;;
			tools)
				for id in $sel; do
					case $id in
						claude)       _update_step "Claude Code" command claude update ;;
						pay-respects) _update_step "pay-respects" install_pay_respects ;;
						bun)          _update_step "bun" bun upgrade ;;
						rclone)       _update_step "rclone" sudo rclone selfupdate ;;
						vicinae)      _update_step "vicinae" python3 $_update_checker install tools vicinae ;;
						monaspace)    _update_step "Monaspace fonts" python3 $_update_checker install tools monaspace ;;
					esac
				done ;;
		esac
	done
	_update_finish
}

# Snooze the update reminder for a while (or turn the snooze off again)
# usage: update_snooze [duration=1d]   e.g. 30m, 2h, 1d, 1w, off
update_snooze () {
	local d=${1:-1d} secs
	case $d in
		off)   command rm -f $_update_state/snooze_until; print "Update reminder is back on"; return ;;
		<->m)  secs=$(( ${d%m} * 60 )) ;;
		<->h)  secs=$(( ${d%h} * 3600 )) ;;
		<->d)  secs=$(( ${d%d} * 86400 )) ;;
		<->w)  secs=$(( ${d%w} * 604800 )) ;;
		*)     print "usage: update_snooze [30m|2h|1d|1w|off]"; return 1 ;;
	esac
	mkdir -p $_update_state
	print $(( EPOCHSECONDS + secs )) > $_update_state/snooze_until
	print "Update reminder snoozed until $(strftime '%a %-d %b %-I:%M%P' $(( EPOCHSECONDS + secs )))"
}

# When updates last ran, whether the reminder is snoozed, and what the last check found
update_status () {
	local last=$(_update_num $_update_state/last_update) snooze=$(_update_num $_update_state/snooze_until)
	local checked total security major
	read -r checked total security major 2>/dev/null < $_update_state/updates.summary
	if (( last )); then
		print "Last updated:  $(strftime '%a %-d %b %-I:%M%P' $last) ($(( (EPOCHSECONDS - last) / 86400 )) days ago)"
	else
		print "Last updated:  not recorded yet"
	fi
	print "Reminder:      every $UPDATE_REMINDER_DAYS days$( (( snooze > EPOCHSECONDS )) && print ", snoozed until $(strftime '%a %-d %b %-I:%M%P' $snooze)")$( [[ -n $UPDATE_REMINDER_OFF ]] && print ' (off: UPDATE_REMINDER_OFF is set)')"
	if [[ -n $checked ]]; then
		print "Last check:    $(strftime '%a %-d %b %-I:%M%P' $checked): $total available ($security security, $major major)"
	else
		print "Last check:    none yet (run outdated)"
	fi
}

# Startup reminder: runs once, just before the first prompt, so it never slows the shell down
_update_reminder () {
	add-zsh-hook -d precmd _update_reminder
	[[ -t 0 && -t 1 && -z $CLAUDECODE && -z $UPDATE_REMINDER_OFF ]] || return 0
	(( $+commands[python3] )) || return 0

	local now=$EPOCHSECONDS checked=0 total=-1 security=0 major=0
	[[ -r $_update_state/updates.summary ]] && read -r checked total security major < $_update_state/updates.summary

	# Keep the saved check fresh: once a day, in the background
	if (( now - checked > 86400 )); then
		nice -n 10 python3 $_update_checker check --quiet &>/dev/null &!
	fi

	local last=$(_update_num $_update_state/last_update)
	(( now < $(_update_num $_update_state/snooze_until) )) && return
	(( now - last < UPDATE_REMINDER_DAYS * 86400 )) && return
	(( now - $(_update_num $_update_state/reminder_shown) < 600 )) && return  # another terminal just asked
	(( total == 0 )) && return  # the last check found nothing to update

	mkdir -p $_update_state
	print $now > $_update_state/reminder_shown

	local when found
	if (( last )); then when="last run $(( (now - last) / 86400 )) days ago"; else when="no update recorded yet"; fi
	if (( total > 0 )); then
		found="$total available"
		(( security || major )) && found+=" (${security} security, ${major} major)"
	else
		found="checking what's available in the background"
	fi
	print -P "%F{yellow}⟳%f %BUpdates%b: $when · $found"
	print -nP "  %F{cyan}o%f overview & pick · %F{cyan}u%f update everything · snooze: %F{cyan}h%f hour, %F{cyan}d%f day, %F{cyan}w%f week · %F{8}other key: not now%f "
	local key
	read -sk1 -t 120 key
	print
	case $key in
		o|O) outdated -u -c ;;
		u|U) update ;;
		h|H) update_snooze 1h ;;
		d|D) update_snooze 1d ;;
		w|W) update_snooze 1w ;;
		*)   print -P "%F{8}Not now. It'll ask again later (update_snooze 1d to quieten it).%f" ;;
	esac
}

# Only hook it in once, not again on every `refresh`
if (( ! ${+_update_reminder_hooked} )); then
	typeset -g _update_reminder_hooked=1
	add-zsh-hook precmd _update_reminder
fi
