# Shared loader for the shell entry points. The assignment text is data.
load_trackrec_config() {
  local assignments assignment key
  assignments="$(python3 -B "$SCRIPT_DIR/trackrec_config.py" read "$1")" || return
  while IFS= read -r assignment; do
    [[ -n "$assignment" ]] || continue
    key="${assignment%%=*}"
    printf -v "$key" '%s' "${assignment#*=}"
  done <<< "$assignments"
}
