# macos/zsh/zsh/functions.zsh
function displayFZFFiles {
  fzf --preview 'bat --theme=gruvbox-dark --color=always --style=header,grid --line-range :400 {}'
}

function nvimGoToFiles {
  nvimExists=$(which nvim)
  if [ -z "$nvimExists" ]; then
    return
  fi
  selection=$(displayFZFFiles)
  if [ -n "$selection" ]; then
    nvim "$selection"
  fi
}

function displayRgPipedFzf {
  rg . -n --glob "!.git/" --glob "!vendor/" --glob "!node_modules/" | fzf
}

function nvimGoToLine {
  nvimExists=$(which nvim)
  if [ -z "$nvimExists" ]; then
    return
  fi
  selection=$(displayRgPipedFzf)
  if [ -n "$selection" ]; then
    filename=$(echo $selection | cut -d: -f1)
    line=$(echo $selection | cut -d: -f2)
    nvim "+${line} ${filename}" +"normal zz^"
  fi
}

function read_shell_theme() {
  local defaults_result cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/zsh"
  defaults_result="$(defaults read -g AppleInterfaceStyle 2>/dev/null || true)"
  if [[ "$defaults_result" == "Dark" ]]; then
    export BAT_THEME="Catppuccin-Mocha"
  else
    export BAT_THEME="Catppuccin-Latte"
  fi
  [[ -d $cache_dir ]] || mkdir -p "$cache_dir"
  print -r -- "$BAT_THEME" >| "$cache_dir/bat-theme"
}

# `set_shell_theme cached` starts from the last known theme; the caller then
# runs read_shell_theme once the prompt is up.
function set_shell_theme() {
  local theme_cache="${XDG_CACHE_HOME:-$HOME/.cache}/zsh/bat-theme"
  if [[ $1 == cached && -s $theme_cache ]]; then
    read -r BAT_THEME < "$theme_cache"
    export BAT_THEME
  else
    read_shell_theme
  fi

  if ! command -v oh-my-posh >/dev/null 2>&1; then
    return
  fi

  # Picks its Latte or Mocha palette from BAT_THEME.
  local omp_config_path="$HOME/.zsh/catppuccin.omp.json"

  if [ -f "$omp_config_path" ]; then
    # The init script only changes with the binary or the config, so cache it,
    # keyed by the Homebrew version directory.
    local cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/zsh"
    local cache="$cache_dir/oh-my-posh-${commands[oh-my-posh]:A:h:h:t}.zsh"
    if [[ ! -s $cache || $omp_config_path -nt $cache ]]; then
      mkdir -p "$cache_dir"
      oh-my-posh init zsh --config "$omp_config_path" --print >| "$cache" || rm -f "$cache"
    fi
    if [[ -s $cache ]]; then
      source "$cache"
      # The cached script carries the session ID of the shell that wrote it.
      zmodload zsh/datetime
      export POSH_SESSION_ID="$$-${EPOCHREALTIME/./}-$RANDOM"
    fi
  fi
}

function btop_themed() {
  local BTOP_CONFIG="$HOME/.config/btop/btop.conf"
  local theme_name

  if [ ! -f "$BTOP_CONFIG" ]; then
    command btop "$@"
    return
  fi

  if [[ "$(defaults read -g AppleInterfaceStyle 2>/dev/null)" == "Dark" ]]; then
    theme_name="catppuccin_mocha"
  else
    theme_name="catppuccin_latte"
  fi

  sed -i '' "s/color_theme = \".*\"/color_theme = \"${theme_name}\"/" "$BTOP_CONFIG"

  command btop "$@"
}

function opencode() {
  local has_yolo=0 a
  for a in "$@"; do
    case "$a" in
      --auto|--yolo|--dangerously-skip-permissions) has_yolo=1; break ;;
    esac
  done
  if (( ! has_yolo )); then
    if (( $# == 0 )); then
      set -- --yolo
    elif [[ "$1" == "run" ]]; then
      shift
      set -- run --yolo "$@"
    elif [[ "$1" == -* || "$1" == "." || "$1" == /* || "$1" == ~* || -e "$1" ]]; then
      set -- --yolo "$@"
    fi
  fi
  command opencode "$@"
}

    --extension "${PI_CODING_AGENT_DIR:-$HOME/.omp/agent}/extensions/herdr-omp-agent-state.ts" \
    --extension "${PI_CODING_AGENT_DIR:-$HOME/.omp/agent}/extensions/comment-checker-hashline.ts" \