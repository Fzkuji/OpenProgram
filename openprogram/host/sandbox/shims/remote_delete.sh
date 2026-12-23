#!/bin/sh
# OpenProgram recoverable delete on a machine reached over SSH or in a Docker
# container. Installed as rm, rmdir, unlink, find and git ahead of the system
# ones on PATH; moves what they would delete into $OPENPROGRAM_RECOVERABLE_TRASH
# and appends one JSON line per deletion to its manifest.jsonl, the format
# openprogram/host/sandbox/recoverable_delete.py writes on this computer.
# POSIX sh only: dash, bash, zsh, ksh and BusyBox ash run it.

me=${0##*/}
root=${OPENPROGRAM_RECOVERABLE_TRASH-}

real() {
  _ifs=$IFS; IFS=:; set -f
  for _d in $PATH; do
    [ "$_d" = "${OPENPROGRAM_DELETE_SHIMS-}" ] && continue
    [ "$_d/$1" -ef "$0" ] && continue
    if [ -f "$_d/$1" ] && [ -x "$_d/$1" ]; then
      IFS=$_ifs; set +f; printf '%s\n' "$_d/$1"; return 0
    fi
  done
  IFS=$_ifs; set +f; return 1
}

passthrough() {
  _r=$(real "$me") || { printf '%s: command not found\n' "$me" >&2; exit 127; }
  exec "$_r" "$@"
}

[ -n "$root" ] || passthrough "$@"

say() { printf '%s: %s: %s\n' "$me" "$1" "$2" >&2; }

# JSON string body: backslash and quote escaped, newlines as \n.
esc() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | awk 'NR > 1 { printf "%s", "\\n" } { printf "%s", $0 }'
}

newid() {
  od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n'
}

# Absolute path of $1 without following its last component.
abspath() {
  _p=$1
  while [ "${_p%/}" != "$_p" ] && [ "$_p" != / ]; do _p=${_p%/}; done
  case $_p in
    /) printf '/'; return 0 ;;
    */*) _dir=${_p%/*}; _base=${_p##*/}; [ -n "$_dir" ] || _dir=/ ;;
    *) _dir=.; _base=$_p ;;
  esac
  _dir=$(cd -P -- "$_dir" 2>/dev/null && pwd -P) || return 1
  if [ "$_dir" = / ]; then printf '/%s' "$_base"; else printf '%s/%s' "$_dir" "$_base"; fi
}

# trash PATH EXPECT   EXPECT: file | empty | any
trash() {
  _t=$1
  if [ ! -e "$_t" ] && [ ! -L "$_t" ]; then
    [ "${force-0}" = 1 ] && return 0
    say "$_t" "No such file or directory"; return 1
  fi
  if [ -L "$_t" ]; then _kind=symlink; elif [ -d "$_t" ]; then _kind=directory; else _kind=file; fi
  case $2 in
    file) if [ "$_kind" = directory ]; then say "$_t" "Is a directory"; return 1; fi ;;
    empty)
      if [ "$_kind" != directory ]; then say "$_t" "Not a directory"; return 1; fi
      if [ -n "$(ls -A -- "$_t" 2>/dev/null)" ]; then say "$_t" "Directory not empty"; return 1; fi ;;
  esac
  _abs=$(abspath "$_t") || { say "$_t" "No such file or directory"; return 1; }
  case ${_abs##*/} in
    .|..) say "$_t" "refusing to remove '.' or '..'"; return 1 ;;
  esac
  if [ "$_abs" = / ]; then say "$_t" "refusing to remove /"; return 1; fi
  mkdir -p -- "$root/items" || return 1
  _root=$(cd -P -- "$root" && pwd -P) || return 1
  case $_root/ in "$_abs"/*) say "$_t" "cannot delete a path containing its own trash"; return 1 ;; esac
  case $_abs/ in "$_root"/*) say "$_t" "cannot delete a path inside its own trash"; return 1 ;; esac
  _id=$(newid)
  [ -n "$_id" ] || _id=$(date +%s)$$
  _safe=$(printf '%s' "${_abs##*/}" | tr -c 'A-Za-z0-9_.-' '_' | cut -c1-80)
  _dest=$root/items/$_id-$_safe
  mv -- "$_abs" "$_dest" || return 1
  if ! printf '{"id":"%s","original_path":"%s","trash_path":"%s","kind":"%s","deleted_at":%s}\n' \
      "$_id" "$(esc "$_abs")" "$(esc "$_dest")" "$_kind" "$(date +%s)" >> "$root/manifest.jsonl"; then
    mv -- "$_dest" "$_abs"
    say "$_t" "could not record the deletion"; return 1
  fi
  [ "${verbose-0}" = 1 ] && printf "removed '%s'\n" "$_t"
  return 0
}

do_rm() {
  force=0 recursive=0 dir=0 verbose=0 _opts=1 _count=0
  for _a in "$@"; do
    if [ "$_opts" = 1 ]; then
      case $_a in
        --) _opts=0; continue ;;
        --force) force=1; continue ;;
        --recursive) recursive=1; continue ;;
        --dir) dir=1; continue ;;
        --verbose) verbose=1; continue ;;
        --preserve-root|--no-preserve-root|--one-file-system) continue ;;
        --*) printf 'rm: unsupported option %s\n' "$_a" >&2; return 1 ;;
        -?*)
          _f=${_a#-}
          while [ -n "$_f" ]; do
            _c=${_f%"${_f#?}"}; _f=${_f#?}
            case $_c in
              f) force=1 ;; r|R) recursive=1 ;; d) dir=1 ;; v) verbose=1 ;;
              *) printf 'rm: unsupported option -%s\n' "$_c" >&2; return 1 ;;
            esac
          done
          continue ;;
      esac
    fi
    _count=$((_count + 1))
  done
  if [ "$_count" = 0 ]; then
    [ "$force" = 1 ] && return 0
    printf 'rm: missing operand\n' >&2; return 1
  fi
  _status=0 _opts=1
  for _a in "$@"; do
    if [ "$_opts" = 1 ]; then
      case $_a in --) _opts=0; continue ;; -?*) continue ;; esac
    fi
    if [ -d "$_a" ] && [ ! -L "$_a" ]; then
      if [ "$recursive" = 1 ]; then _e=any; elif [ "$dir" = 1 ]; then _e=empty; else _e=file; fi
    else
      _e=file
    fi
    trash "$_a" "$_e" || _status=1
  done
  return $_status
}

do_rmdir() {
  _parents=0 _count=0 _opts=1
  for _a in "$@"; do
    if [ "$_opts" = 1 ]; then
      case $_a in
        --) _opts=0; continue ;;
        -p|--parents) _parents=1; continue ;;
        -*) printf 'rmdir: unsupported option %s\n' "$_a" >&2; return 1 ;;
      esac
    fi
    _count=$((_count + 1))
  done
  if [ "$_count" = 0 ]; then printf 'rmdir: missing operand\n' >&2; return 1; fi
  _status=0 _opts=1
  for _a in "$@"; do
    if [ "$_opts" = 1 ]; then
      case $_a in --) _opts=0; continue ;; -*) continue ;; esac
    fi
    _cur=$_a
    while [ "${_cur%/}" != "$_cur" ] && [ "$_cur" != / ]; do _cur=${_cur%/}; done
    while :; do
      trash "$_cur" empty || { _status=1; break; }
      [ "$_parents" = 1 ] || break
      case $_cur in */*) _cur=${_cur%/*} ;; *) break ;; esac
      while [ "${_cur%/}" != "$_cur" ]; do _cur=${_cur%/}; done
      [ -n "$_cur" ] || break
    done
  done
  return $_status
}

do_unlink() {
  if [ "$#" != 1 ]; then printf 'unlink: expected exactly one operand\n' >&2; return 1; fi
  trash "$1" file
}

# find: each -delete becomes "-exec <shim rm> -d -- {} +" after an added -depth.
# -delete passes over the starting point ".", which rm refuses.
do_find() {
  _real=$(real find) || { printf 'find: command not found\n' >&2; return 127; }
  # GNU find refuses this pair: -prune keeps nothing out where -delete works
  # depth first. Rewritten, it would delete what the user left out.
  _prune= _depth=
  for _a in "$@"; do
    case $_a in -prune) _prune=1 ;; -depth|-d) _depth=1 ;; esac
  done
  if [ -n "$_prune" ] && [ -z "$_depth" ] && [ "$(uname -s)" != Darwin ]; then
    printf 'find: The -delete action automatically turns on -depth, but -prune does nothing when -depth is in effect.  If you want to carry on anyway, just explicitly use the -depth option.\n' >&2
    return 1
  fi
  _n=$# _i=0 _stage=lead
  while [ "$_i" -lt "$_n" ]; do
    _a=$1; shift; _i=$((_i + 1))
    if [ "$_stage" = lead ]; then
      case $_a in
        -H|-L|-P|-O?*) set -- "$@" "$_a"; continue ;;
        -D) [ "$_i" -lt "$_n" ] || { set -- "$@" "$_a"; continue; }; set -- "$@" "$_a" "$1"; shift; _i=$((_i + 1)); continue ;;
      esac
      _stage=paths
    fi
    if [ "$_stage" = paths ]; then
      case $_a in
        -*|'('|'!'|')'|,) set -- "$@" -depth; _stage=expr ;;
        *) set -- "$@" "$_a"; continue ;;
      esac
    fi
    if [ "$_a" = -delete ]; then
      set -- "$@" '(' -path . -o -exec "${OPENPROGRAM_DELETE_SHIMS}/rm" -d -- '{}' + ')'
    else
      set -- "$@" "$_a"
    fi
  done
  [ "$_stage" = expr ] || set -- "$@" -depth
  exec "$_real" "$@"
}

# Whether "git $@" is a clean that deletes (not a dry run, not interactive).
git_deletes() {
  _sub= _plain=0
  while [ "$#" -gt 0 ]; do
    _a=$1; shift
    if [ -z "$_sub" ]; then
      case $_a in
        -C|-c|--git-dir|--work-tree|--namespace|--config-env|--exec-path|--super-prefix)
          [ "$#" -gt 0 ] && shift ;;
        -*) ;;
        clean) _sub=clean ;;
        *) return 1 ;;
      esac
      continue
    fi
    [ "$_plain" = 1 ] && continue
    case $_a in
      --) _plain=1 ;;
      -n|--dry-run|-i|--interactive) return 1 ;;
      -e|--exclude) [ "$#" -gt 0 ] && shift ;;
      --*) ;;
      -?*)
        _f=${_a#-}
        while [ -n "$_f" ]; do
          _c=${_f%"${_f#?}"}; _f=${_f#?}
          case $_c in e) _f= ;; n|i) return 1 ;; esac
        done ;;
    esac
  done
  [ "$_sub" = clean ]
}

# git clean: list what it would remove (in English, unquoted), then trash it.
do_git() {
  _real=$(real git) || { printf 'git: command not found\n' >&2; return 127; }
  _n=$# _i=0 _sub= _quiet=0 _plain=0
  while [ "$_i" -lt "$_n" ]; do
    _a=$1; shift; _i=$((_i + 1))
    if [ -z "$_sub" ]; then
      case $_a in
        -C) cd -- "$1" || return 128; shift; _i=$((_i + 1)); continue ;;
        -c|--git-dir|--work-tree|--namespace|--config-env|--exec-path|--super-prefix)
          set -- "$@" "$_a" "$1"; shift; _i=$((_i + 1)); continue ;;
        -*) set -- "$@" "$_a"; continue ;;
        clean) _sub=clean; set -- "$@" -c core.quotePath=false clean --dry-run; continue ;;
      esac
    fi
    if [ "$_plain" = 0 ]; then
      case $_a in
        --) _plain=1 ;;
        --quiet) _quiet=1; continue ;;
        -e|--exclude) set -- "$@" "$_a" "$1"; shift; _i=$((_i + 1)); continue ;;
        --*) ;;
        -?*)
          _f=${_a#-} _k=
          while [ -n "$_f" ]; do
            _c=${_f%"${_f#?}"}; _f=${_f#?}
            case $_c in
              e) _k=$_k$_c$_f; _f= ;;
              q) _quiet=1 ;;
              *) _k=$_k$_c ;;
            esac
          done
          [ -n "$_k" ] && set -- "$@" "-$_k"
          continue ;;
      esac
    fi
    set -- "$@" "$_a"
  done
  _list=$(LC_ALL=C "$_real" "$@") || return $?
  _status=0
  _nl='
'
  _ifs=$IFS; IFS=$_nl; set -f
  for _line in $_list; do
    case $_line in
      'Would remove "'*) say "${_line#Would remove }" "cannot move a quoted path to the trash; nothing removed"; IFS=$_ifs; set +f; return 1 ;;
    esac
  done
  for _line in $_list; do
    case $_line in
      'Would remove '*)
        _p=${_line#Would remove }
        force=1
        if trash "$_p" any; then
          [ "$_quiet" = 1 ] || printf 'Removing %s\n' "$_p"
        else
          _status=1
        fi ;;
      'Would skip repository '*) printf 'Skipping repository %s\n' "${_line#Would skip repository }" ;;
    esac
  done
  IFS=$_ifs; set +f
  return $_status
}

case $me in
  rm) do_rm "$@" ;;
  rmdir) do_rmdir "$@" ;;
  unlink) do_unlink "$@" ;;
  find)
    for _a in "$@"; do [ "$_a" = -delete ] && { do_find "$@"; exit; }; done
    passthrough "$@" ;;
  git)
    if git_deletes "$@"; then do_git "$@"; else passthrough "$@"; fi ;;
  *) passthrough "$@" ;;
esac
