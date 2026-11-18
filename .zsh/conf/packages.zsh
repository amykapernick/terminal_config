# Package install/update functions. Loaded by zsh, but also sourced by
# setup_terminal.sh (bash), so keep this file bash-compatible: no zsh-only syntax.

# True when running under WSL
_is_wsl () {
	[ -n "$WSL_DISTRO_NAME" ] || command grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null
}

# Pick the Ubuntu 24.04+ "t64" package name when it exists, so the same list works on older WSL distros
_apt_name () {
	if apt-cache show "${1}t64" >/dev/null 2>&1; then echo "${1}t64"; else echo "$1"; fi
}

# Install stylelint SMACSS/SCSS/order configs as dev dependencies
install_stylelint () {
	npm install --save-dev stylelint-config-property-sort-order-smacss stylelint-scss stylelint-order
}

# Install eslint with airbnb-base, import and react plugins
install_eslint () {
	npm install eslint eslint-config-airbnb-base eslint-plugin-import eslint-plugin-react
}

# Install/upgrade the Doppler CLI with brew
update_doppler () {
	brew install dopplerhq/cli/doppler
}

# Install the global npm tools
install_global () {
	npm install -g npm-check license netlify-cli qnm @azure/static-web-apps-cli linkinator concurrently
}

# Install the Homebrew tools
install_brew () {
	brew tap azure/functions
	brew tap charmbracelet/tap
	brew install \
		gh starship fnm zoxide fzf python \
		eza bat fd ripgrep rm-improved curlie xh tldr jq git-delta glow \
		gnupg ffmpeg \
		dopplerhq/cli/doppler azure-functions-core-tools@4 \
		charmbracelet/tap/gum ngrok/ngrok/ngrok
}

# Install the apt packages (plus the WSL-only extras when run under WSL)
install_utilities () {
	local pkgs="ca-certificates wget unzip zip gawk lsb-release xdg-utils php-cli zsh python3-pip pipx fonts-powerline fonts-liberation"

	if _is_wsl
	then
		# wslu provides wslview (open links/files in Windows)
		pkgs="$pkgs wslu"
		# Libraries headless Chrome/Puppeteer needs, which a WSL install doesn't ship with
		local lib
		for lib in libasound2 libatk-bridge2.0-0 libatk1.0-0 libcups2 libgtk-3-0 libglib2.0-0
		do
			pkgs="$pkgs $(_apt_name $lib)"
		done
		pkgs="$pkgs libgbm1 libnss3 libnspr4 libdrm2 libxkbcommon0 libpango-1.0-0 libcairo2 libx11-xcb1 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libxss1 libxtst6"
	fi

	sudo apt-get update
	sudo apt-get install -y $pkgs
}

# Install the global Python packages (gen_colours needs pyperclip, pyhumps and fire)
install_pip () {
	pip3 install --user --break-system-packages requests python-dotenv pyperclip pyhumps fire
}

# Install pay-respects (replacement for thefuck) from its GitHub release into ~/.local/bin
# Skips the optional AI module, which sends failed commands to an online service.
install_pay_respects () {
	local tmp
	tmp=$(mktemp -d) || return
	gh release download -R iffse/pay-respects -p '*-x86_64-unknown-linux-musl.tar.zst' -D "$tmp" &&
		tar --zstd -xf "$tmp"/*.tar.zst -C "$tmp" &&
		install -m755 "$tmp/pay-respects" "$tmp/_pay-respects-module-100-runtime-rules" ~/.local/bin/ &&
		pay-respects --version
	command rm -rf "$tmp"
}

# Install rclone from rclone.org instead of Ubuntu's package, which only gets security fixes
# (afterwards `outdated` checks it and `sudo rclone selfupdate` updates it)
install_rclone () {
	sudo -v || return
	if dpkg -s rclone >/dev/null 2>&1
	then
		sudo apt remove -y rclone || return
	fi
	command curl -fsSL https://rclone.org/install.sh | sudo bash
	rclone version | head -1
}

# Install rclone and pay-respects
install_other () {
	install_rclone
	install_pay_respects
}

# ---------------------------------------------------------------------------
# Updates. `outdated` (updates.zsh) shows what's out of date and why, and installs
# what you pick using the update_* functions below. `update` does all of it.
# ---------------------------------------------------------------------------

# Script that checks every source for updates (no sudo, installs nothing)
_update_checker="$HOME/functions/updates/check_updates.py"

# True if a command exists
_has () {
	command -v "$1" >/dev/null 2>&1
}

# Where update state lives: last run, snooze, saved check results
_update_state_dir () {
	echo "${XDG_STATE_HOME:-$HOME/.local/state}/terminal_config"
}

# Remember that updates just ran (the reminder counts from this)
_update_mark_done () {
	local dir
	dir=$(_update_state_dir)
	mkdir -p "$dir" && date +%s > "$dir/last_update"
}

# Run one update step. In a terminal it's a single line: a spinner with the step's latest output
# line, which turns into a tick (or a cross plus the last lines of the log) when it's done. The full
# output goes to ~/.local/state/terminal_config/update-logs/. Steps that ask questions (-i), and
# everything when UPDATE_VERBOSE=1 or there's no terminal, show their full output instead.
# Failures are collected for the summary at the end.
# usage: _update_step [-i] <title> <command> [args...]
_update_step () {
	local interactive=0
	if [ "$1" = "-i" ]; then interactive=1; shift; fi
	local title=$1
	shift
	if [ "$interactive" = 1 ] || [ -n "$UPDATE_VERBOSE" ] || [ ! -t 1 ]
	then
		printf '\n\033[1;34m==> %s\033[0m\n' "$title"
		_update_ran=$(( ${_update_ran:-0} + 1 ))
		if ! "$@"
		then
			_update_failed="${_update_failed:+$_update_failed, }$title"
			printf '\033[31m!! %s failed\033[0m\n' "$title"
		fi
		[ "$interactive" = 1 ] && echo
		return 0
	fi

	local dir log start pid rc last cols room frame i=0 frames='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
	[ -n "$ZSH_VERSION" ] && setopt localoptions nomonitor nonotify  # no "[1] 1234" job chatter
	dir="$(_update_state_dir)/update-logs"
	mkdir -p "$dir"
	log="$dir/$(printf '%s' "$title" | tr -c 'A-Za-z0-9._-' '_').log"
	start=$(date +%s)
	( "$@" ) >"$log" 2>&1 </dev/null &
	pid=$!
	while kill -0 "$pid" 2>/dev/null
	do
		cols=$(tput cols 2>/dev/null || echo 80)
		last=$(tail -c 3000 "$log" 2>/dev/null | tr '\r' '\n' | sed 's/\x1b\[[0-9;?]*[a-zA-Z]//g; s/[[:space:]]\{1,\}/ /g' | grep -v '^ *$' | tail -n 1)
		room=$(( cols - ${#title} - 8 ))
		[ "$room" -lt 0 ] && room=0
		frame=${frames:$i:1}
		printf '\r\033[K  \033[36m%s\033[0m %s  \033[2m%s\033[0m' "$frame" "$title" "${last:0:$room}"
		i=$(( (i + 1) % 10 ))
		sleep 0.2
	done
	wait "$pid"
	rc=$?
	_update_ran=$(( ${_update_ran:-0} + 1 ))
	if [ "$rc" -eq 0 ]
	then
		printf '\r\033[K  \033[32m✓\033[0m %s \033[2m%ss\033[0m\n' "$title" "$(( $(date +%s) - start ))"
	else
		_update_failed="${_update_failed:+$_update_failed, }$title"
		printf '\r\033[K  \033[31m✗ %s failed\033[0m \033[2m(full log: %s)\033[0m\n' "$title" "${log/#$HOME/~}"
		tail -n 12 "$log" | sed 's/^/      /'
	fi
	return 0
}

# Keep sudo's password cached while a long update runs, so later steps don't stop to ask.
# Stops when _update_finish runs, when this shell exits, or after 2 hours at most.
_update_keep_sudo () {
	[ -n "$ZSH_VERSION" ] && setopt localoptions nomonitor nonotify
	[ -n "$_update_sudo_pid" ] && kill "$_update_sudo_pid" 2>/dev/null
	local parent=$$
	( n=0; while [ $n -lt 120 ] && kill -0 "$parent" 2>/dev/null && sudo -n -v 2>/dev/null; do sleep 60; n=$((n + 1)); done ) >/dev/null 2>&1 &
	_update_sudo_pid=$!
	disown 2>/dev/null  # so stopping it later doesn't print a "terminated" job message
}

# Print which steps failed, mark updates as done and re-check what's still outstanding
_update_finish () {
	if [ -n "$_update_sudo_pid" ]; then kill "$_update_sudo_pid" 2>/dev/null; _update_sudo_pid=""; fi
	echo
	local nfailed=0
	[ -n "$_update_failed" ] && nfailed=$(printf '%s\n' "$_update_failed" | tr ',' '\n' | wc -l)
	if [ -n "$_update_failed" ]
	then
		printf '\033[33mRan %s steps: %s worked, %s failed\033[0m\n' "${_update_ran:-0}" "$(( ${_update_ran:-0} - nfailed ))" "$nfailed"
		printf '\033[31mFailed: %s\033[0m (the errors are above; full logs in %s)\n' "$_update_failed" "$(_update_state_dir | sed "s|^$HOME|~|")/update-logs"
	else
		printf '\033[32mAll %s update steps worked.\033[0m\n' "${_update_ran:-0}"
	fi
	_update_ran=0
	_update_mark_done
	if _has python3 && [ -f "$_update_checker" ]
	then
		python3 "$_update_checker" check --quiet
		local checked total security major
		read -r checked total security major < "$(_update_state_dir)/updates.summary"
		if [ "${total:-0}" -gt 0 ]
		then
			echo "$total still outstanding (held back, phased or manual): run outdated to see them"
		else
			echo "Everything is up to date."
		fi
	fi
}

# Update everything outdated lists (except a new Ubuntu release); `outdated -u` to pick instead
update () {
	_update_failed="" _update_ran=0
	sudo -v || return
	_update_keep_sudo
	# Fresh check first: the AppImage, .deb, extension, vicinae and project installers use it
	echo "Checking what's out of date..."
	python3 "$_update_checker" check --quiet
	_update_step "Ubuntu packages (apt)" update_ubuntu
	_update_step "apt package list" install_utilities
	_update_step "Hand-installed .debs" python3 "$_update_checker" install debs all
	_has snap && _update_step "Snaps" update_snaps
	_has flatpak && _update_step "Flatpaks" update_flatpaks
	_update_step "AppImages" python3 "$_update_checker" install appimage all
	_has fwupdmgr && _update_step -i "Firmware" update_firmware
	_has gnome-shell && _update_step "GNOME extensions" update_gnome_extensions
	_update_step "Vicinae extensions" python3 "$_update_checker" install vicinae all
	_update_step "vicinae and Monaspace fonts" python3 "$_update_checker" install tools vicinae monaspace
	_update_step "Homebrew" update_brew
	_update_step "Homebrew package list" install_brew
	_update_step "Terminal config (~)" update_config
	_update_step "oh-my-zsh and plugins" update_plugins
	_update_step "Node LTS" update_node
	_update_step "npm globals" update_npm_global
	_update_step "pip packages" install_pip
	_update_step "pip upgrades" update_pip
	_has pipx && _update_step "pipx apps" pipx upgrade-all
	_has gh && _update_step "gh extensions" gh extension upgrade --all
	_has claude && _update_step "Claude Code" command claude update
	_update_step "pay-respects" install_pay_respects
	_has bun && _update_step "bun" bun upgrade
	_update_step "Your projects" python3 "$_update_checker" install projects all
	_update_finish
}

# apt update/upgrade: everything, or only the named packages
# (release upgrades are separate: upgrade_ubuntu_release)
# usage: update_ubuntu [package...]
update_ubuntu () {
	# No terminal to answer questions on (e.g. inside update): keep your existing config files
	# and take the default answers, rather than wait on a prompt nobody can see
	local env=""
	local -a opts
	opts=()
	if [ ! -t 0 ]
	then
		env="DEBIAN_FRONTEND=noninteractive"
		opts=(-o 'Dpkg::Options::=--force-confdef' -o 'Dpkg::Options::=--force-confold')
	fi
	sudo $env apt update || return
	if [ $# -gt 0 ]
	then
		sudo $env apt install --only-upgrade -y "${opts[@]}" "$@"
	else
		sudo $env apt upgrade -y "${opts[@]}" && sudo $env apt autoremove -y
	fi
}

# Refresh snaps: all of them, or only the named ones
# usage: update_snaps [snap...]
update_snaps () {
	sudo snap refresh "$@"
}

# Update flatpak apps and runtimes: all of them (and remove unused runtimes), or only the named ones
# usage: update_flatpaks [app-id...]
update_flatpaks () {
	flatpak update -y "$@" || return
	[ $# -gt 0 ] || flatpak uninstall --unused -y
}

# Install firmware updates from LVFS (asks before installing and before any restart)
update_firmware () {
	fwupdmgr refresh >/dev/null 2>&1
	fwupdmgr update
	# exit code 2 means there was nothing to update
	case $? in 0|2) return 0 ;; *) return 1 ;; esac
}

# brew update + upgrade: everything, or only the named formulae/casks
# usage: update_brew [name...]
update_brew () {
	brew update && brew upgrade "$@"
}

# Upgrade global npm packages to their latest versions: all outdated ones, or only the named ones
# usage: update_npm_global [package...]
update_npm_global () {
	[ $# -gt 0 ] || set -- $(npm outdated -g --json 2>/dev/null | jq -r 'keys[]')
	[ $# -gt 0 ] || { echo "Global npm packages are up to date"; return 0; }
	npm install -g $(for p in "$@"; do echo "$p@latest"; done)
}

# Upgrade the user pip packages: all outdated ones, or only the named ones
# usage: update_pip [package...]
update_pip () {
	[ $# -gt 0 ] || set -- $(pip3 list --user --outdated --format=json --disable-pip-version-check 2>/dev/null | jq -r '.[].name')
	[ $# -gt 0 ] || { echo "pip packages are up to date"; return 0; }
	pip3 install --user --break-system-packages -U "$@"
}

# Update GNOME extensions: the ones outdated found (or the named ones), then GNOME's own
# updater as a backstop. Either way they take effect after you log out and back in.
# usage: update_gnome_extensions [uuid...]
update_gnome_extensions () {
	[ $# -gt 0 ] || set -- all
	python3 "$_update_checker" install gnome "$@" || return
	gdbus call --session --dest org.gnome.Shell.Extensions --object-path /org/gnome/Shell/Extensions \
		--method org.gnome.Shell.Extensions.CheckForUpdates >/dev/null 2>&1 || true
}

# Pull the latest terminal config into ~ (fast-forward only, so local work is never touched)
update_config () {
	git -C ~ pull --ff-only && git -C ~ submodule update --init
}

# Upgrade to the next Ubuntu release (stable releases only, asks before doing anything)
upgrade_ubuntu_release () {
	sudo apt install -y update-manager-core
	sudo do-release-upgrade
}

# Show the Ubuntu version
check_ubuntu () {
	lsb_release -a
}

# Install and switch to a Node version with fnm (default: latest LTS). Global npm packages
# live inside each Node version, so the ones you had are reinstalled on the new one.
# usage: update_node [version=lts]
update_node () {
	local version=${1:-lts} before after globals
	before=$(fnm current 2>/dev/null)
	globals=$(npm ls -g --depth=0 --json 2>/dev/null | jq -r '.dependencies // {} | keys[] | select(. != "npm" and . != "corepack")' 2>/dev/null)
	if [ "$version" = lts ]
	then
		fnm install --lts && fnm use lts-latest && fnm default lts-latest
	else
		fnm install "$version" && fnm use "$version" && fnm default "$version"
	fi || return
	after=$(fnm current)
	install_global
	if [ "$before" != "$after" ] && [ -n "$globals" ]
	then
		echo "Moving global npm packages from $before to $after"
		npm install -g $globals
	fi
}

# Update oh-my-zsh and the submodules (zsh plugins, git-summary)
update_plugins () {
	zsh "$ZSH/tools/upgrade.sh"
	git -C ~ submodule update --init --remote --merge .zsh/plugins git-summary
	echo "Plugins updated - commit the new submodule versions in ~ when you're happy"
}
