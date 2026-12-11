# Shared loader for the shell entry points. The assignment text is data.
load_trackrec_config() {
  local assignments assignment key
  assignments="$(python3 -B "$SCRIPT_DIR/trackrec_config.py" "${2:-read}" "$1")" || return
  while IFS= read -r assignment; do
    [[ -n "$assignment" ]] || continue
    key="${assignment%%=*}"
    printf -v "$key" '%s' "${assignment#*=}"
    if [[ "${2:-}" == credentials ]]; then
      export "$key"
    fi
  done <<< "$assignments"
}
