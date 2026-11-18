# Your git repos: overview, picker/walk-through and reminder - zsh only.
# The checking, fetching and walking through is done by ~/functions/repos/check_repos.py.
#
# The first prompt in a new terminal shows a one-line summary (uncommitted changes, branches to
# push, main/prod to pull, old branches, repos with no remote) at most once every
# REPO_REMINDER_HOURS (default 24), and asks what to do. Only uncommitted/unpushed work untouched
# for REPO_REMINDER_MIN_AGE hours (default 2) makes it ask, so what you're in the middle of
# doesn't nag. Separately, every REPO_FETCH_HOURS (default 6) a background fetch runs (https via
# your gh login, never SSH) and fast-forwards main/prod wherever nobody's working on it.
# Set REPO_REMINDER_OFF=1 (e.g. in ~/.env) to turn both off.

zmodload zsh/datetime
typeset -g REPO_REMINDER_HOURS=${REPO_REMINDER_HOURS:-24}
typeset -g REPO_FETCH_HOURS=${REPO_FETCH_HOURS:-6}
typeset -g _repos_state=${XDG_STATE_HOME:-$HOME/.local/state}/terminal_config
typeset -g _repos_checker=~/functions/repos/check_repos.py

# A number from a state file (0 if it's missing or garbled)
_repos_num () {
	local v
	[[ -r $1 ]] && v=$(<$1)
	v=${v//[^0-9]/}
	print -- ${v:-0}
}

# What needs doing in your repos: uncommitted changes, commits to push, main/prod to pull, old
# branches to delete, repos with no remote. -p picks what to deal with (fzf) and goes through
# them one repo at a time; -f fetches every repo first (and fast-forwards main/prod where safe).
# usage: repos [-p] [-f]
repos () {
	local pick=0 fetch=0 opt
	for opt; do
		case $opt in
			-p) pick=1 ;;
			-f) fetch=1 ;;
			-pf|-fp) pick=1 fetch=1 ;;
			*) print "usage: repos [-p] [-f]"; return 1 ;;
		esac
	done
	(( fetch )) && python3 $_repos_checker fetch
	if (( pick )); then _repos_pick; else python3 $_repos_checker table; fi
}

# Pick what to deal with, grouped like the overview and all ticked (Space on a heading toggles
# the whole section), then go through each repo: commit, push, pull, delete old branches
_repos_pick () {
	(( $+commands[fzf] )) || { print "fzf isn't installed: run repos for the list"; return 1 }
	local -a lines chosen
	lines=("${(@f)$(python3 $_repos_checker pick)}")
	lines=(${lines:#})
	(( $#lines )) || { print -P "%F{green}✓%f Everything is committed, pushed and tidy"; return 0 }
	chosen=("${(@f)$(print -rl -- $lines | fzf --multi --ansi --reverse --no-sort --height=80% \
		--marker='󰄲 ' --gutter='󰄱' --color='marker:green,gutter:-1' \
		--delimiter=$'\t' --with-nth=4.. \
		--bind "load:select-all,ctrl-a:select-all,ctrl-d:deselect-all" \
		--bind "space:transform:python3 ${(q)_repos_checker} toggle {n} {+n}" \
		--bind "tab:transform:python3 ${(q)_repos_checker} toggle {n} {+n}" \
		--header 'Space: tick/untick (on a heading: the whole section) · Ctrl-A: all · Ctrl-D: none · Enter: go through them · Esc: cancel' \
		--preview "python3 ${(q)_repos_checker} show {1} {2} {3}" --preview-window=down,40%,wrap)}")
	chosen=(${${chosen:#}:#section$'\t'*})
	(( $#chosen )) || return 0
	python3 $_repos_checker walk $chosen
}

# Snooze the repo reminder for a while (or turn the snooze off again)
# usage: repos_snooze [duration=1d]   e.g. 30m, 2h, 1d, 1w, off
repos_snooze () {
	local d=${1:-1d} secs
	case $d in
		off)   command rm -f $_repos_state/repos.snooze_until; print "Repo reminder is back on"; return ;;
		<->m)  secs=$(( ${d%m} * 60 )) ;;
		<->h)  secs=$(( ${d%h} * 3600 )) ;;
		<->d)  secs=$(( ${d%d} * 86400 )) ;;
		<->w)  secs=$(( ${d%w} * 604800 )) ;;
		*)     print "usage: repos_snooze [30m|2h|1d|1w|off]"; return 1 ;;
	esac
	mkdir -p $_repos_state
	print $(( EPOCHSECONDS + secs )) > $_repos_state/repos.snooze_until
	print "Repo reminder snoozed until $(strftime '%a %-d %b %-I:%M%P' $(( EPOCHSECONDS + secs )))"
}

# Startup reminder: runs once, just before the first prompt
_repos_reminder () {
	add-zsh-hook -d precmd _repos_reminder
	[[ -t 0 && -t 1 && -z $CLAUDECODE && -z $REPO_REMINDER_OFF ]] || return 0
	(( $+commands[python3] )) || return 0

	local now=$EPOCHSECONDS
	# Fetch (and fast-forward main/prod) in the background every few hours
	if (( now - $(_repos_num $_repos_state/repos.fetched) > REPO_FETCH_HOURS * 3600 )); then
		mkdir -p $_repos_state
		print $now > $_repos_state/repos.fetched  # so other terminals don't start one too
		nice -n 10 python3 $_repos_checker fetch --quiet &>/dev/null &!
	fi

	(( now < $(_repos_num $_repos_state/repos.snooze_until) )) && return
	(( now - $(_repos_num $_repos_state/repos.reminder_shown) < REPO_REMINDER_HOURS * 3600 )) && return
	mkdir -p $_repos_state
	print $now > $_repos_state/repos.reminder_shown  # also stops other terminals asking
	python3 $_repos_checker summary || return 0

	print -nP "  %F{cyan}p%f pick & go through · %F{cyan}o%f overview · snooze: %F{cyan}d%f day, %F{cyan}w%f week · %F{8}other key: not now%f "
	local key
	read -sk1 -t 120 key
	print
	case $key in
		p|P) repos -p ;;
		o|O) repos ;;
		d|D) repos_snooze 1d ;;
		w|W) repos_snooze 1w ;;
		*)   print -P "%F{8}Not now. It'll ask again in ${REPO_REMINDER_HOURS}h (repos -p any time).%f" ;;
	esac
}

# Only hook it in once, not again on every `refresh`
if (( ! ${+_repos_reminder_hooked} )); then
	typeset -g _repos_reminder_hooked=1
	add-zsh-hook precmd _repos_reminder
fi
