#!/usr/bin/env bash
set -euo pipefail

BASE="/home/app-manager/applications/cinemistou"
UPLOADER="$BASE/media-uploader"
S3="$BASE/media-s3"
DOWNLOADS_BOT="$BASE/qbittorrent-downloads/completed/cinemistou-bot"
LOG="$BASE/cinemistou-media.log"
INGEST_EXTRACT_DIR=""

die() {
  echo "ERROR: $*" >&2
  exit 1
}

log_msg() {
  local line
  line="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$line"
  echo "$line" >> "$LOG"
}

usage() {
  cat <<'EOF'
Usage: cinemistou-media <command> [args...]

Commands:
  status
    Show media-s3 mount status, media-uploader usage/counts, and log files.
  ls <uploader|s3> [relpath]
    List files and sizes strictly under media-uploader or media-s3.
  log <name> [lines]
    Show last N lines (default 50, max 500) of <name>.log in cinemistou/.
  verify <series|movies> <name>
    Compare .mp4/.mkv/.srt counts, zero-byte files, and sizes between uploader and S3.
  probe <series|movies|uploader> <relpath>
    Run ffprobe on a file or 1 sample file per season under media-s3 or media-uploader.
  swap <series|movies> <name> [--delete-ext mkv|mp4] [--bwlimit 100-2500] [--dry-run]
    Throttled rsync (--inplace --remove-source-files, default 1800 kB/s) from uploader to S3.
    --delete-ext only deletes S3 originals that have a matching non-empty .mp4 in uploader.
  remux <series|movies> <name> [--cpus 1-8] [--test]
    Lossless video copy (hvc1 if HEVC) + AAC 128k stereo + sidecar .srt extraction.
  transcode <series|movies> <name> [--preset fast|medium|slow] [--crf 18-28] [--cpus 1-8] [--test]
    HEVC libx265 (default medium, crf 22, 8 CPUs) + AAC 128k stereo + sidecar .srt extraction.
  ingest <movies|series> --src <rel> --dest <rel> --langs <iso3-csv> [options]
    Read-only ingest from qbittorrent-downloads/completed/cinemistou-bot into media-s3.
    Options: [--max-height 1080] [--tonemap sdr|keep] [--mode auto|remux|transcode]
             [--audio-channels 2|keep] [--cpus 1-8] [--preset fast|medium|slow]
             [--crf 18-28] [--bwlimit 100-2500] [--dry-run]
EOF
}

validate_category() {
  case "${1:-}" in
    series|movies) ;;
    *) die "Category must be 'series' or 'movies', got: ${1:-<empty>}" ;;
  esac
}

validate_relpath() {
  local p="$1"
  if [[ -z "$p" ]]; then
    die "Path must not be empty"
  fi
  if [[ "$p" == /* || "$p" == -* ]]; then
    die "Path must be relative and must not start with '-': $p"
  fi
  if [[ "$p" == *$'\n'* || "$p" == *$'\r'* ]]; then
    die "Path must not contain newlines"
  fi
  if [[ "$p" == ".." || "$p" == "../"* || "$p" == *"/../"* || "$p" == *"/.." ]]; then
    die "Path must not contain '..' traversal segments: $p"
  fi
}

resolve_under() {
  local root="$1"
  local rel="$2"
  local target
  target="$(realpath -m -- "$root/$rel")"
  if [[ "$target" != "$root" && "$target" != "$root/"* ]]; then
    die "Resolved path escapes allowed root: $rel"
  fi
  printf '%s\n' "$target"
}

require_s3_mounted() {
  if [[ ! -d "$S3/series" || ! -d "$S3/movies" ]]; then
    die "media-s3 does not appear mounted (missing series/ or movies/ under $S3)"
  fi
}

validate_int_range() {
  local name="$1" val="$2" min="$3" max="$4"
  if [[ ! "$val" =~ ^[0-9]+$ ]]; then
    die "$name must be an integer ($min-$max), got: $val"
  fi
  if (( val < min || val > max )); then
    die "$name must be between $min and $max, got: $val"
  fi
}

count_ext() {
  local dir="$1" ext="$2"
  find "$dir" -type f -name "*.$ext" | wc -l | tr -d '[:space:]'
}

cmd_status() {
  echo "=== S3 MOUNT ==="
  if [[ -d "$S3/series" && -d "$S3/movies" ]]; then
    echo "OK: media-s3 mounted ($S3)"
  else
    echo "NOT MOUNTED: missing series/ or movies/ under $S3"
  fi

  echo ""
  echo "=== MEDIA-UPLOADER ==="
  if [[ -d "$UPLOADER" ]]; then
    du -sh "$UPLOADER"
    find "$UPLOADER" -mindepth 1 -maxdepth 1 -type d -exec du -sh {} + | sort -h || true
    echo "mp4: $(count_ext "$UPLOADER" mp4) | mkv: $(count_ext "$UPLOADER" mkv) | srt: $(count_ext "$UPLOADER" srt) | zero-byte: $(find "$UPLOADER" -type f ! -name '.nobackup' -size 0 | wc -l | tr -d '[:space:]')"
  else
    echo "MISSING: $UPLOADER"
  fi

  echo ""
  echo "=== LOGS ==="
  find "$BASE" -maxdepth 1 -type f -name '*.log' -exec ls -lh {} + | sort || echo "(none)"
}

cmd_ls() {
  local which="${1:-}"
  local rel="${2:-}"
  local root target
  case "$which" in
    uploader) root="$UPLOADER" ;;
    s3)
      require_s3_mounted
      root="$S3"
      ;;
    *) die "Usage: cinemistou-media ls <uploader|s3> [relpath]" ;;
  esac
  if [[ -z "$rel" ]]; then
    target="$root"
  else
    validate_relpath "$rel"
    target="$(resolve_under "$root" "$rel")"
  fi
  [[ -e "$target" ]] || die "Not found: $target"
  if [[ -d "$target" ]]; then
    ls -lhA -- "$target"
  else
    ls -lh -- "$target"
  fi
}

cmd_log() {
  local name="${1:-}"
  local lines="${2:-50}"
  [[ -n "$name" ]] || die "Usage: cinemistou-media log <name> [lines]"
  if [[ ! "$name" =~ ^[A-Za-z0-9._-]+(\.log)?$ ]]; then
    die "Invalid log name: $name"
  fi
  validate_int_range "lines" "$lines" 1 500
  if [[ "$name" != *.log ]]; then
    name="$name.log"
  fi
  local target
  target="$(resolve_under "$BASE" "$name")"
  [[ -f "$target" ]] || die "Log file not found: $name"
  tail -n "$lines" -- "$target"
}

cmd_verify() {
  local category="${1:-}"
  local name="${2:-}"
  validate_category "$category"
  validate_relpath "$name"
  require_s3_mounted

  local up_dir s3_dir
  up_dir="$(resolve_under "$UPLOADER" "$name")"
  s3_dir="$(resolve_under "$S3/$category" "$name")"

  [[ -d "$up_dir" ]] || die "Uploader directory not found: $up_dir"
  [[ -d "$s3_dir" ]] || die "S3 directory not found: $s3_dir"

  local up_mp4 up_mkv up_srt up_zero s3_mp4 s3_mkv s3_srt
  up_mp4="$(count_ext "$up_dir" mp4)"
  up_mkv="$(count_ext "$up_dir" mkv)"
  up_srt="$(count_ext "$up_dir" srt)"
  up_zero="$(find "$up_dir" -type f -size 0 | wc -l | tr -d '[:space:]')"
  s3_mp4="$(count_ext "$s3_dir" mp4)"
  s3_mkv="$(count_ext "$s3_dir" mkv)"
  s3_srt="$(count_ext "$s3_dir" srt)"

  echo "=== UPLOADER: $name ==="
  echo "Size     : $(du -sh "$up_dir" | cut -f1)"
  echo "Files    : mp4=$up_mp4 | mkv=$up_mkv | srt=$up_srt | zero-byte=$up_zero"
  echo ""
  echo "=== S3: $category/$name ==="
  echo "Size     : $(du -sh "$s3_dir" | cut -f1)"
  echo "Files    : mp4=$s3_mp4 | mkv=$s3_mkv | srt=$s3_srt"

  if (( up_mp4 == 0 )); then
    die "No .mp4 files found in $up_dir"
  fi
  if (( up_zero > 0 )); then
    find "$up_dir" -type f -size 0
    die "Found $up_zero zero-byte file(s) in $up_dir"
  fi
  echo "OK: verification passed ($up_mp4 mp4, 0 zero-byte)"
}

probe_one() {
  local f="$1"
  echo "File: $(basename "$f") ($(du -h "$f" | cut -f1))"
  ffprobe -hide_banner -loglevel error \
    -show_entries format=duration,bit_rate \
    -show_entries stream=index,codec_type,codec_name,channels,bit_rate:stream_tags=language \
    -of default=noprint_wrappers=1 -- "$f"
}

cmd_probe() {
  local category="${1:-}"
  local rel="${2:-}"
  local target
  if [[ "$category" == "uploader" ]]; then
    validate_relpath "$rel"
    target="$(resolve_under "$UPLOADER" "$rel")"
  else
    validate_category "$category"
    validate_relpath "$rel"
    require_s3_mounted
    target="$(resolve_under "$S3/$category" "$rel")"
  fi
  [[ -e "$target" ]] || die "Not found: $target"

  if [[ -f "$target" ]]; then
    probe_one "$target"
    return 0
  fi

  local subdirs=()
  mapfile -d $'\0' -t subdirs < <(find "$target" -mindepth 1 -maxdepth 1 -type d -print0 | sort -zV)
  if (( ${#subdirs[@]} == 0 )); then
    local sample
    sample="$(find "$target" -maxdepth 1 -type f \( -name '*.mkv' -o -name '*.mp4' \) -print0 | sort -z | head -z -n 1 | tr -d '\0' || true)"
    [[ -n "$sample" ]] || die "No media files found in $target"
    probe_one "$sample"
  else
    local d cnt sample
    for d in "${subdirs[@]}"; do
      cnt="$(find "$d" -maxdepth 1 -type f \( -name '*.mkv' -o -name '*.mp4' \) | wc -l | tr -d '[:space:]')"
      sample="$(find "$d" -maxdepth 1 -type f \( -name '*.mkv' -o -name '*.mp4' \) -print0 | sort -z | head -z -n 1 | tr -d '\0' || true)"
      echo "--- [$(basename "$d") | $cnt eps] ---"
      if [[ -n "$sample" ]]; then
        probe_one "$sample"
      else
        echo "(no media files)"
      fi
    done
  fi
}

cmd_swap() {
  local category="${1:-}"
  local name="${2:-}"
  shift 2 || die "Usage: cinemistou-media swap <series|movies> <name> [--delete-ext mkv|mp4] [--bwlimit 100-2500] [--dry-run]"
  validate_category "$category"
  validate_relpath "$name"
  require_s3_mounted

  local delete_ext="" bwlimit=1800 dry_run=0
  while (( $# > 0 )); do
    case "$1" in
      --delete-ext)
        shift
        delete_ext="${1:-}"
        case "$delete_ext" in
          mkv|mp4) ;;
          *) die "--delete-ext must be 'mkv' or 'mp4', got: $delete_ext" ;;
        esac
        ;;
      --bwlimit)
        shift
        bwlimit="${1:-}"
        validate_int_range "--bwlimit" "$bwlimit" 100 2500
        ;;
      --dry-run)
        dry_run=1
        ;;
      *) die "Unknown option for swap: $1" ;;
    esac
    shift
  done

  local src_dir dst_dir
  src_dir="$(resolve_under "$UPLOADER" "$name")"
  dst_dir="$(resolve_under "$S3/$category" "$name")"
  [[ -d "$src_dir" ]] || die "Source directory not found: $src_dir"
  [[ -d "$dst_dir" ]] || die "Destination directory not found: $dst_dir"

  local mp4_count zero_count
  mp4_count="$(count_ext "$src_dir" mp4)"
  zero_count="$(find "$src_dir" -type f -size 0 | wc -l | tr -d '[:space:]')"
  (( mp4_count >= 1 )) || die "No .mp4 files in $src_dir"
  (( zero_count == 0 )) || die "Found $zero_count zero-byte file(s) in $src_dir; aborting swap"

  if [[ -n "$delete_ext" ]]; then
    local up_mp4 rel rel_base s3_old deleted=0
    while IFS= read -r -d $'\0' up_mp4; do
      rel="${up_mp4#"$src_dir"/}"
      rel_base="${rel%.mp4}"
      s3_old="$dst_dir/$rel_base.$delete_ext"
      if [[ -f "$s3_old" ]]; then
        if (( dry_run == 1 )); then
          echo "[dry-run] Would delete: $s3_old"
        else
          rm -f -- "$s3_old"
        fi
        deleted=$(( deleted + 1 ))
      fi
    done < <(find "$src_dir" -type f -name '*.mp4' -size +0c -print0 | sort -z)
    log_msg "swap $category/$name: matched $deleted .$delete_ext file(s) for deletion (dry_run=$dry_run)"
  fi

  local rsync_args=(
    -r --inplace --remove-source-files
    "--bwlimit=$bwlimit"
    --info=progress2
  )
  if (( dry_run == 1 )); then
    rsync_args+=(--dry-run)
  fi

  log_msg "swap start: $category/$name ($mp4_count mp4, bwlimit=${bwlimit}kB/s, dry_run=$dry_run)"
  ionice -c 3 rsync "${rsync_args[@]}" -- "$src_dir/" "$dst_dir/"

  if (( dry_run == 0 )); then
    find "$src_dir" -depth -type d -empty -delete
    log_msg "swap done: $category/$name"
  else
    log_msg "swap dry-run done: $category/$name"
  fi
}

is_text_sub() {
  case "$1" in
    subrip|srt|mov_text|ass|ssa|webvtt|text) return 0 ;;
    *) return 1 ;;
  esac
}

cmd_encode() {
  local mode="$1"
  shift
  local category="${1:-}"
  local name="${2:-}"
  shift 2 || die "Usage: cinemistou-media $mode <series|movies> <name> [options]"
  validate_category "$category"
  validate_relpath "$name"
  require_s3_mounted

  local preset="medium" crf=22 cpus=8 test_only=0
  while (( $# > 0 )); do
    case "$1" in
      --cpus)
        shift
        cpus="${1:-}"
        validate_int_range "--cpus" "$cpus" 1 8
        ;;
      --test)
        test_only=1
        ;;
      --preset)
        [[ "$mode" == "transcode" ]] || die "--preset is only valid for transcode"
        shift
        preset="${1:-}"
        case "$preset" in
          fast|medium|slow) ;;
          *) die "--preset must be fast, medium, or slow; got: $preset" ;;
        esac
        ;;
      --crf)
        [[ "$mode" == "transcode" ]] || die "--crf is only valid for transcode"
        shift
        crf="${1:-}"
        validate_int_range "--crf" "$crf" 18 28
        ;;
      *) die "Unknown option for $mode: $1" ;;
    esac
    shift
  done

  local src_root target
  src_root="$S3/$category"
  target="$(resolve_under "$src_root" "$name")"
  [[ -e "$target" ]] || die "Not found in S3: $target"

  local files=()
  if [[ -f "$target" ]]; then
    files=("$target")
  else
    mapfile -d $'\0' -t files < <(find "$target" -type f \( -name '*.mkv' -o -name '*.mp4' \) -print0 | sort -z)
  fi
  (( ${#files[@]} > 0 )) || die "No .mkv/.mp4 files found under $target"

  local processed=0 f rel rel_dir out_dir s3_dir base final_mp4 tmp_mp4
  for f in "${files[@]}"; do
    rel="${f#"$src_root"/}"
    rel_dir="$(dirname "$rel")"
    out_dir="$(resolve_under "$UPLOADER" "$rel_dir")"
    s3_dir="$(dirname "$f")"
    base="$(basename "$f")"
    base="${base%.mkv}"
    base="${base%.mp4}"
    final_mp4="$out_dir/$base.mp4"
    tmp_mp4="$out_dir/.$base.tmp.mp4"

    mkdir -p -- "$out_dir"
    if [[ -s "$final_mp4" ]]; then
      echo "Skipping (exists): $base"
      continue
    fi

    local v_codec="" a_eng="" a_fre="" a_any=0 s_eng="" s_eng_codec="" s_fre="" s_fre_codec=""
    local line kv idx ctype cname clang
    local kvs=()
    while IFS= read -r line; do
      idx="" ctype="" cname="" clang=""
      IFS='|' read -r -a kvs <<< "$line"
      for kv in "${kvs[@]}"; do
        case "$kv" in
          index=*) idx="${kv#index=}" ;;
          codec_name=*) cname="${kv#codec_name=}" ;;
          codec_type=*) ctype="${kv#codec_type=}" ;;
          tag:language=*) clang="${kv#tag:language=}" ;;
        esac
      done
      cname="${cname,,}"
      clang="${clang,,}"
      [[ -n "$idx" ]] || continue
      case "$ctype" in
        video)
          if [[ -z "$v_codec" ]]; then
            v_codec="$cname"
          fi
          ;;
        audio)
          a_any=1
          if [[ -z "$a_eng" && ( "$clang" == "eng" || "$clang" == "en" ) ]]; then
            a_eng="0:$idx"
          elif [[ -z "$a_fre" && ( "$clang" == "fra" || "$clang" == "fre" || "$clang" == "fr" ) ]]; then
            a_fre="0:$idx"
          fi
          ;;
        subtitle)
          if is_text_sub "$cname"; then
            if [[ -z "$s_eng" && ( "$clang" == "eng" || "$clang" == "en" ) ]]; then
              s_eng="0:$idx"
              s_eng_codec="$cname"
            elif [[ -z "$s_fre" && ( "$clang" == "fra" || "$clang" == "fre" || "$clang" == "fr" ) ]]; then
              s_fre="0:$idx"
              s_fre_codec="$cname"
            fi
          fi
          ;;
      esac
    done < <(ffprobe -v error -show_entries stream=index,codec_name,codec_type:stream_tags=language -of compact=p=0:nk=0 -- "$f")

    if [[ -z "$v_codec" ]]; then
      die "ffprobe found no video stream in $f"
    fi

    local args=(-nostdin -y -hide_banner -loglevel warning -threads "$cpus" -i "$f" -map 0:v:0)
    local mapped_audio=0
    if [[ -n "$a_eng" ]]; then
      args+=(-map "$a_eng")
      mapped_audio=$(( mapped_audio + 1 ))
    fi
    if [[ -n "$a_fre" ]]; then
      args+=(-map "$a_fre")
      mapped_audio=$(( mapped_audio + 1 ))
    fi
    if (( mapped_audio == 0 && a_any == 1 )); then
      args+=(-map 0:a:0?)
      mapped_audio=1
    fi

    if [[ "$mode" == "remux" ]]; then
      args+=(-c:v copy)
      if [[ "$v_codec" == "hevc" ]]; then
        args+=(-tag:v hvc1)
      fi
    else
      args+=(-c:v libx265 -crf "$crf" -preset "$preset" -x265-params "pools=$cpus" -tag:v hvc1)
    fi

    if (( mapped_audio >= 1 )); then
      args+=(-c:a aac -b:a 128k -ac 2 -disposition:a:0 default)
      if (( mapped_audio >= 2 )); then
        args+=(-disposition:a:1 0)
      fi
    fi

    args+=(-movflags +faststart -f mp4 "$tmp_mp4")

    local tmp_en_srt="" final_en_srt="" tmp_fr_srt="" final_fr_srt=""
    if [[ -n "$s_eng" && ! -f "$s3_dir/$base.en.srt" && ! -f "$s3_dir/$base.eng.srt" && ! -s "$out_dir/$base.en.srt" ]]; then
      tmp_en_srt="$out_dir/.$base.en.tmp.srt"
      final_en_srt="$out_dir/$base.en.srt"
      if [[ "$s_eng_codec" == "subrip" || "$s_eng_codec" == "srt" ]]; then
        args+=(-map "$s_eng" -c:s copy "$tmp_en_srt")
      else
        args+=(-map "$s_eng" -c:s srt "$tmp_en_srt")
      fi
    fi
    if [[ -n "$s_fre" && ! -f "$s3_dir/$base.fr.srt" && ! -f "$s3_dir/$base.fre.srt" && ! -f "$s3_dir/$base.fra.srt" && ! -s "$out_dir/$base.fr.srt" ]]; then
      tmp_fr_srt="$out_dir/.$base.fr.tmp.srt"
      final_fr_srt="$out_dir/$base.fr.srt"
      if [[ "$s_fre_codec" == "subrip" || "$s_fre_codec" == "srt" ]]; then
        args+=(-map "$s_fre" -c:s copy "$tmp_fr_srt")
      else
        args+=(-map "$s_fre" -c:s srt "$tmp_fr_srt")
      fi
    fi

    log_msg "$mode start: $base (v=$v_codec, cpus=$cpus, a_eng=${a_eng:-none}, a_fre=${a_fre:-none}, s_en=${s_eng:-none}, s_fr=${s_fre:-none})"
    if ! nice -n 15 ionice -c 3 ffmpeg "${args[@]}" 2>>"$LOG"; then
      rm -f -- "$tmp_mp4" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      log_msg "$mode FAILED: $base"
      exit 1
    fi

    mv -f -- "$tmp_mp4" "$final_mp4"
    if [[ -n "$tmp_en_srt" && -s "$tmp_en_srt" ]]; then
      mv -f -- "$tmp_en_srt" "$final_en_srt"
    elif [[ -n "$tmp_en_srt" ]]; then
      rm -f -- "$tmp_en_srt"
    fi
    if [[ -n "$tmp_fr_srt" && -s "$tmp_fr_srt" ]]; then
      mv -f -- "$tmp_fr_srt" "$final_fr_srt"
    elif [[ -n "$tmp_fr_srt" ]]; then
      rm -f -- "$tmp_fr_srt"
    fi

    log_msg "$mode done: $base ($(du -h "$f" | cut -f1) -> $(du -h "$final_mp4" | cut -f1))"
    processed=$(( processed + 1 ))
    if (( test_only == 1 )); then
      echo "Test mode: stopping after 1 episode."
      break
    fi
  done
  log_msg "$mode finished: $category/$name (processed=$processed)"
}

cmd_ingest() {
  local category="${1:-}"
  shift || die "Usage: cinemistou-media ingest <movies|series> --src <rel> --dest <rel> --langs <iso3-csv> [options]"
  validate_category "$category"

  local src_rel="" dest_rel="" langs_csv="" max_height=1080 tonemap="sdr" mode="auto"
  local audio_channels="2" cpus=8 preset="medium" crf=22 bwlimit=1800 dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      --src)
        shift
        src_rel="${1:-}"
        ;;
      --dest)
        shift
        dest_rel="${1:-}"
        ;;
      --langs)
        shift
        langs_csv="${1:-}"
        ;;
      --max-height)
        shift
        max_height="${1:-}"
        validate_int_range "--max-height" "$max_height" 480 2160
        ;;
      --tonemap)
        shift
        tonemap="${1:-}"
        case "$tonemap" in
          sdr|keep) ;;
          *) die "--tonemap must be 'sdr' or 'keep', got: $tonemap" ;;
        esac
        ;;
      --mode)
        shift
        mode="${1:-}"
        case "$mode" in
          auto|remux|transcode) ;;
          *) die "--mode must be 'auto', 'remux', or 'transcode', got: $mode" ;;
        esac
        ;;
      --audio-channels)
        shift
        audio_channels="${1:-}"
        case "$audio_channels" in
          2|keep) ;;
          *) die "--audio-channels must be '2' or 'keep', got: $audio_channels" ;;
        esac
        ;;
      --cpus)
        shift
        cpus="${1:-}"
        validate_int_range "--cpus" "$cpus" 1 8
        ;;
      --preset)
        shift
        preset="${1:-}"
        case "$preset" in
          fast|medium|slow) ;;
          *) die "--preset must be fast, medium, or slow; got: $preset" ;;
        esac
        ;;
      --crf)
        shift
        crf="${1:-}"
        validate_int_range "--crf" "$crf" 18 28
        ;;
      --bwlimit)
        shift
        bwlimit="${1:-}"
        validate_int_range "--bwlimit" "$bwlimit" 100 2500
        ;;
      --dry-run)
        dry_run=1
        ;;
      *) die "Unknown option for ingest: $1" ;;
    esac
    shift
  done

  validate_relpath "$src_rel"
  validate_relpath "$dest_rel"
  langs_csv="${langs_csv,,}"
  if [[ ! "$langs_csv" =~ ^[a-z]{2,3}(,[a-z]{2,3})*$ ]]; then
    die "--langs must be comma-separated ISO-639 codes (e.g. 'eng,fra'), got: ${langs_csv:-<empty>}"
  fi
  if (( dry_run == 0 )); then
    require_s3_mounted
  fi

  local src_path stage_dir dest_s3
  src_path="$(resolve_under "$DOWNLOADS_BOT" "$src_rel")"
  stage_dir="$(resolve_under "$UPLOADER" "$dest_rel")"
  dest_s3="$(resolve_under "$S3/$category" "$dest_rel")"
  [[ -e "$src_path" ]] || die "Source path not found under $DOWNLOADS_BOT: $src_rel"

  # Normalize requested languages list.
  local req_langs=() raw_lang norm_lang
  local raw_langs_arr=()
  IFS=',' read -r -a raw_langs_arr <<< "$langs_csv"
  for raw_lang in "${raw_langs_arr[@]}"; do
    case "$raw_lang" in
      fre|fr|fra) norm_lang="fra" ;;
      en|eng) norm_lang="eng" ;;
      ja|jap|jpn) norm_lang="jpn" ;;
      ko|kor) norm_lang="kor" ;;
      es|spa) norm_lang="spa" ;;
      de|ger|deu) norm_lang="deu" ;;
      it|ita) norm_lang="ita" ;;
      *) norm_lang="$raw_lang" ;;
    esac
    req_langs+=("$norm_lang")
  done
  local req_langs_json
  req_langs_json="$(printf '%s\n' "${req_langs[@]}" | jq -R . | jq -s .)"

  # Read-only discovery: NEVER modify, move, or delete files under $DOWNLOADS_BOT.
  local scan_root="$src_path"
  INGEST_EXTRACT_DIR=""
  cleanup_ingest() {
    if [[ -n "${INGEST_EXTRACT_DIR:-}" && -d "${INGEST_EXTRACT_DIR}" ]]; then
      rm -rf -- "$INGEST_EXTRACT_DIR"
    fi
  }
  trap cleanup_ingest EXIT

  local files=()
  if [[ -f "$src_path" ]]; then
    local fsize
    fsize="$(stat -c%s -- "$src_path")"
    if (( fsize >= 15 * 1024 * 1024 )); then
      files=("$src_path")
    fi
  else
    mapfile -d $'\0' -t files < <(
      find "$src_path" -type f -size +15M \
        \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' -o -iname '*.avi' \) \
        ! -ipath '*/sample/*' ! -iname '*sample*' \
        -print0 | sort -z
    )
  fi

  if (( ${#files[@]} == 0 )) && [[ -d "$src_path" ]]; then
    local rar_archives=() rar_file=""
    mapfile -d $'\0' -t rar_archives < <(
      find "$src_path" -type f \
        \( -iregex '.*\.part0*1\.rar$' \
           -o \( -iname '*.rar' ! -iregex '.*\.part[0-9]+\.rar$' \) \) \
        -print0 | sort -z
    )
    if (( ${#rar_archives[@]} > 0 )); then
      if (( dry_run == 1 )); then
        for rar_file in "${rar_archives[@]}"; do
          echo "[dry-run] Would extract RAR archive: $rar_file"
        done
        return 0
      fi
      INGEST_EXTRACT_DIR="$(resolve_under "$UPLOADER" ".extract/ingest-$$")"
      mkdir -p -- "$INGEST_EXTRACT_DIR"
      for rar_file in "${rar_archives[@]}"; do
        log_msg "ingest extract: $rar_file -> $INGEST_EXTRACT_DIR"
        unar -f -q -o "$INGEST_EXTRACT_DIR" "$rar_file"
      done
      scan_root="$INGEST_EXTRACT_DIR"
      mapfile -d $'\0' -t files < <(
        find "$INGEST_EXTRACT_DIR" -type f -size +15M \
          \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' -o -iname '*.avi' \) \
          ! -ipath '*/sample/*' ! -iname '*sample*' \
          -print0 | sort -z
      )
    fi
  fi

  (( ${#files[@]} > 0 )) || die "No viable video files (>=15 MB) found under $src_path"

  local multi_file=0
  if (( ${#files[@]} > 1 )); then
    multi_file=1
  fi

  local f rel rel_dir out_dir base final_mp4 tmp_mp4
  local probe_json meta_json
  local v_codec v_width v_height v_transfer v_bitrate src_dur
  local is_hdr needs_scale needs_codec high_bitrate chosen_mode
  local max_width=1920
  if (( max_height != 1080 )); then
    max_width=$(( (max_height * 16) / 9 ))
  fi

  local processed=0
  for f in "${files[@]}"; do
    if [[ -f "$scan_root" ]]; then
      out_dir="$stage_dir"
    elif (( multi_file == 1 )); then
      rel="${f#"$scan_root"/}"
      rel_dir="$(dirname "$rel")"
      if [[ "$rel_dir" == "." ]]; then
        out_dir="$stage_dir"
      else
        out_dir="$(resolve_under "$stage_dir" "$rel_dir")"
      fi
    else
      out_dir="$stage_dir"
    fi

    base="$(basename "$f")"
    base="${base%.*}"
    final_mp4="$out_dir/$base.mp4"
    tmp_mp4="$out_dir/.$base.tmp.mp4"

    if (( dry_run == 0 )); then
      mkdir -p -- "$out_dir"
    fi

    probe_json="$(ffprobe -v error -print_format json -show_format -show_streams -- "$f")"
    meta_json="$(printf '%s' "$probe_json" | jq -c --argjson want "$req_langs_json" '
      def normlang($raw):
        (($raw // "") | ascii_downcase | gsub("^[[:space:]]+|[[:space:]]+$"; "")) as $l |
        if ($l == "fra" or $l == "fre" or $l == "fr" or $l == "french" or $l == "francais") then "fra"
        elif ($l == "eng" or $l == "en" or $l == "english") then "eng"
        elif ($l == "jpn" or $l == "jap" or $l == "ja" or $l == "japanese") then "jpn"
        elif ($l == "kor" or $l == "ko" or $l == "korean") then "kor"
        elif ($l == "spa" or $l == "es" or $l == "spanish") then "spa"
        elif ($l == "deu" or $l == "ger" or $l == "de" or $l == "german") then "deu"
        elif ($l == "ita" or $l == "it" or $l == "italian") then "ita"
        elif ($l == "" or $l == "und") then "und"
        else $l[0:3] end;
      def infertitle($title):
        (($title // "") | ascii_upcase) as $t |
        if ($t | test("(^|[^A-Z0-9])(VFF|TRUEFRENCH|VF2|FR2|VFI|VOF|VFB|VFQ|VF|VQ|FRENCH|FRAN[CÇç]AIS|FRA|FRE|FR)([^A-Z0-9]|$)")) then "fra"
        elif ($t | test("(^|[^A-Z0-9])(ENGLISH|ENG|VO|EN)([^A-Z0-9]|$)")) then "eng"
        elif ($t | test("(^|[^A-Z0-9])(JAPANESE|JAP|JPN)([^A-Z0-9]|$)")) then "jpn"
        elif ($t | test("(^|[^A-Z0-9])(KOREAN|KOR)([^A-Z0-9]|$)")) then "kor"
        elif ($t | test("(^|[^A-Z0-9])(SPANISH|ESP|SPA)([^A-Z0-9]|$)")) then "spa"
        elif ($t | test("(^|[^A-Z0-9])(GERMAN|GER|DEU)([^A-Z0-9]|$)")) then "deu"
        elif ($t | test("(^|[^A-Z0-9])(ITALIAN|ITA)([^A-Z0-9]|$)")) then "ita"
        else "und" end;
      def is_text_sub($c):
        (($c // "") | ascii_downcase) as $lc |
        ($lc == "subrip" or $lc == "srt" or $lc == "mov_text" or $lc == "ass" or $lc == "ssa" or $lc == "webvtt" or $lc == "text");
      def is_bad_audio($t):
        (($t // "") | ascii_downcase | test("commentary|audio.?desc|audiodescription|descriptive|director"));
      (.streams // []) as $streams |
      (.format // {}) as $fmt |
      ([$streams[] | select(.codec_type == "video")][0] // null) as $v |
      ([$streams[] | select(.codec_type == "audio") | {
        index: .index,
        title: (.tags.title // ""),
        lang: (normlang(.tags.language) as $nl | if $nl == "und" then infertitle(.tags.title) else $nl end),
        bad: is_bad_audio(.tags.title)
      }]) as $audios |
      ([$streams[] | select(.codec_type == "subtitle" and is_text_sub(.codec_name)) | {
        index: .index,
        codec: ((.codec_name // "") | ascii_downcase),
        lang: (normlang(.tags.language) as $nl | if $nl == "und" then infertitle(.tags.title) else $nl end),
        forced: ((.disposition.forced // 0) == 1)
      }]) as $subs |
      {
        has_video: ($v != null),
        v_codec: (($v.codec_name // "") | ascii_downcase),
        v_width: ($v.width // 0),
        v_height: ($v.height // 0),
        v_transfer: (($v.color_transfer // "") | ascii_downcase),
        v_bitrate: (($v.bit_rate // $fmt.bit_rate // "0") | tonumber? // 0),
        duration: (($fmt.duration // $v.duration // "0") | tonumber? // 0),
        has_any_audio: (($audios | length) > 0),
        first_audio_lang: ($audios[0].lang // "und"),
        selected_audio: (
          reduce $want[] as $wl ([];
            if any(.[]; .lang == $wl) then .
            else
              ([ $audios[] | select(.lang == $wl and (.bad | not)) ][0]
                // [ $audios[] | select(.lang == $wl) ][0]) as $hit |
              if $hit != null then . + [{index: $hit.index, lang: $wl}] else . end
            end
          )
        ),
        sub_eng: (
          [ $subs[] | select(.lang == "eng" and (.forced | not)) ][0]
          // [ $subs[] | select(.lang == "eng") ][0]
          // null
        ),
        sub_fra: (
          [ $subs[] | select(.lang == "fra" and (.forced | not)) ][0]
          // [ $subs[] | select(.lang == "fra") ][0]
          // null
        )
      }
    ')"

    if [[ "$(printf '%s' "$meta_json" | jq -r '.has_video')" != "true" ]]; then
      die "ffprobe found no video stream in $f"
    fi

    v_codec="$(printf '%s' "$meta_json" | jq -r '.v_codec')"
    v_width="$(printf '%s' "$meta_json" | jq -r '.v_width')"
    v_height="$(printf '%s' "$meta_json" | jq -r '.v_height')"
    v_transfer="$(printf '%s' "$meta_json" | jq -r '.v_transfer')"
    v_bitrate="$(printf '%s' "$meta_json" | jq -r '.v_bitrate | floor')"
    src_dur="$(printf '%s' "$meta_json" | jq -r '.duration')"

    is_hdr=0
    if [[ "$v_transfer" == "smpte2084" || "$v_transfer" == "arib-std-b67" ]]; then
      is_hdr=1
    fi
    needs_scale=0
    if (( v_height > max_height || v_width > max_width )); then
      needs_scale=1
    fi
    needs_codec=0
    if [[ "$v_codec" != "h264" && "$v_codec" != "hevc" ]]; then
      needs_codec=1
    fi
    high_bitrate=0
    if (( v_bitrate > 10000000 )); then
      high_bitrate=1
    fi

    if [[ "$mode" == "auto" ]]; then
      if (( needs_scale == 1 || needs_codec == 1 || high_bitrate == 1 )) || [[ "$tonemap" == "sdr" && "$is_hdr" -eq 1 ]]; then
        chosen_mode="transcode"
      else
        chosen_mode="remux"
      fi
    else
      chosen_mode="$mode"
    fi

    local args=(-nostdin -y -hide_banner -loglevel warning -threads "$cpus" -i "$f" -map 0:v:0)
    local sel_audio_count mapped_audio=0 i=0 a_idx a_lang
    sel_audio_count="$(printf '%s' "$meta_json" | jq -r '.selected_audio | length')"
    local has_any_audio
    has_any_audio="$(printf '%s' "$meta_json" | jq -r '.has_any_audio')"

    if (( sel_audio_count > 0 )); then
      for (( i = 0; i < sel_audio_count; i++ )); do
        a_idx="$(printf '%s' "$meta_json" | jq -r ".selected_audio[$i].index")"
        a_lang="$(printf '%s' "$meta_json" | jq -r ".selected_audio[$i].lang")"
        args+=(-map "0:$a_idx" "-metadata:s:a:$mapped_audio" "language=$a_lang")
        mapped_audio=$(( mapped_audio + 1 ))
      done
    elif [[ "$has_any_audio" == "true" ]]; then
      local first_audio_lang
      first_audio_lang="$(printf '%s' "$meta_json" | jq -r '.first_audio_lang // "und"')"
      if [[ -z "$first_audio_lang" || "$first_audio_lang" == "und" ]]; then
        args+=(-map 0:a:0? "-metadata:s:a:0" "language=${req_langs[0]}")
      else
        args+=(-map 0:a:0?)
      fi
      mapped_audio=1
    fi

    if [[ "$chosen_mode" == "remux" ]]; then
      args+=(-c:v copy)
      if [[ "$v_codec" == "hevc" ]]; then
        args+=(-tag:v hvc1)
      fi
    else
      local vf_parts=()
      if (( needs_scale == 1 )); then
        vf_parts+=("scale='min(${max_width},iw)':'min(${max_height},ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2")
      fi
      if [[ "$tonemap" == "sdr" && "$is_hdr" -eq 1 ]]; then
        vf_parts+=("zscale=pin=bt2020:min=bt2020nc:tin=${v_transfer}:rin=tv:p=bt2020:m=bt2020nc:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p")
      else
        vf_parts+=("format=yuv420p")
      fi
      local vf_chain
      vf_chain="$(IFS=,; echo "${vf_parts[*]}")"
      args+=(-vf "$vf_chain" -c:v libx265 -crf "$crf" -preset "$preset" -x265-params "pools=$cpus" -tag:v hvc1)
    fi

    if (( mapped_audio >= 1 )); then
      if [[ "$audio_channels" == "2" ]]; then
        args+=(-c:a aac -b:a 128k -ac 2)
      else
        args+=(-c:a aac -b:a 192k)
      fi
      args+=(-disposition:a:0 default)
      for (( i = 1; i < mapped_audio; i++ )); do
        args+=("-disposition:a:$i" 0)
      done
    fi

    args+=(-movflags +faststart -f mp4 "$tmp_mp4")

    local s_eng_idx s_eng_codec s_fre_idx s_fre_codec
    local tmp_en_srt="" final_en_srt="" tmp_fr_srt="" final_fr_srt=""
    s_eng_idx="$(printf '%s' "$meta_json" | jq -r '.sub_eng.index // empty')"
    s_eng_codec="$(printf '%s' "$meta_json" | jq -r '.sub_eng.codec // empty')"
    s_fre_idx="$(printf '%s' "$meta_json" | jq -r '.sub_fra.index // empty')"
    s_fre_codec="$(printf '%s' "$meta_json" | jq -r '.sub_fra.codec // empty')"

    if [[ -n "$s_eng_idx" && ! -s "$out_dir/$base.en.srt" ]]; then
      tmp_en_srt="$out_dir/.$base.en.tmp.srt"
      final_en_srt="$out_dir/$base.en.srt"
      if [[ "$s_eng_codec" == "subrip" || "$s_eng_codec" == "srt" ]]; then
        args+=(-map "0:$s_eng_idx" -c:s copy "$tmp_en_srt")
      else
        args+=(-map "0:$s_eng_idx" -c:s srt "$tmp_en_srt")
      fi
    fi
    if [[ -n "$s_fre_idx" && ! -s "$out_dir/$base.fr.srt" ]]; then
      tmp_fr_srt="$out_dir/.$base.fr.tmp.srt"
      final_fr_srt="$out_dir/$base.fr.srt"
      if [[ "$s_fre_codec" == "subrip" || "$s_fre_codec" == "srt" ]]; then
        args+=(-map "0:$s_fre_idx" -c:s copy "$tmp_fr_srt")
      else
        args+=(-map "0:$s_fre_idx" -c:s srt "$tmp_fr_srt")
      fi
    fi

    if (( dry_run == 1 )); then
      echo "[dry-run] $base: mode=$chosen_mode (v=$v_codec ${v_width}x${v_height} hdr=$is_hdr br=$v_bitrate) langs=$langs_csv audio_mapped=$mapped_audio s_en=${s_eng_idx:-none} s_fr=${s_fre_idx:-none}"
      echo "[dry-run] ffmpeg ${args[*]}"
      processed=$(( processed + 1 ))
      continue
    fi

    if [[ -s "$final_mp4" ]]; then
      echo "Skipping (exists): $base"
      processed=$(( processed + 1 ))
      continue
    fi

    log_msg "ingest $chosen_mode start: $base (v=$v_codec ${v_width}x${v_height} hdr=$is_hdr, langs=$langs_csv, mapped_audio=$mapped_audio)"
    if ! nice -n 15 ionice -c 3 ffmpeg "${args[@]}" 2>>"$LOG"; then
      rm -f -- "$tmp_mp4" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      log_msg "ingest FAILED: $base"
      exit 1
    fi

    if [[ ! -s "$tmp_mp4" ]]; then
      rm -f -- "$tmp_mp4" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      die "Output .mp4 is empty: $base"
    fi

    local out_dur dur_ok
    out_dur="$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 -- "$tmp_mp4" | head -n 1 || echo 0)"
    dur_ok="$(jq -n --arg s "${src_dur:-0}" --arg o "${out_dur:-0}" '
      ($s | tonumber? // 0) as $sn |
      ($o | tonumber? // 0) as $on |
      if $sn <= 10 then true
      elif $on <= 0 then false
      else ((($on - $sn) | if . < 0 then -. else . end) / $sn) <= 0.03 end
    ')"
    if [[ "$dur_ok" != "true" ]]; then
      rm -f -- "$tmp_mp4" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      die "Duration check failed for $base (src=${src_dur}s out=${out_dur}s, >3% drift)"
    fi

    mv -f -- "$tmp_mp4" "$final_mp4"
    if [[ -n "$tmp_en_srt" && -s "$tmp_en_srt" ]]; then
      mv -f -- "$tmp_en_srt" "$final_en_srt"
    elif [[ -n "$tmp_en_srt" ]]; then
      rm -f -- "$tmp_en_srt"
    fi
    if [[ -n "$tmp_fr_srt" && -s "$tmp_fr_srt" ]]; then
      mv -f -- "$tmp_fr_srt" "$final_fr_srt"
    elif [[ -n "$tmp_fr_srt" ]]; then
      rm -f -- "$tmp_fr_srt"
    fi

    log_msg "ingest done: $base ($(du -h "$f" | cut -f1) -> $(du -h "$final_mp4" | cut -f1))"
    processed=$(( processed + 1 ))
  done

  if (( dry_run == 1 )); then
    echo "[dry-run] Would rsync $stage_dir/ -> $dest_s3/ (bwlimit=${bwlimit}kB/s)"
    return 0
  fi

  find "$stage_dir" -type f -name '.*.tmp.*' -delete
  local mp4_count zero_count
  mp4_count="$(count_ext "$stage_dir" mp4)"
  zero_count="$(find "$stage_dir" -type f -size 0 | wc -l | tr -d '[:space:]')"
  (( mp4_count >= 1 )) || die "No .mp4 files produced in $stage_dir"
  (( zero_count == 0 )) || die "Found $zero_count zero-byte file(s) in $stage_dir; aborting rsync"

  mkdir -p -- "$dest_s3"
  log_msg "ingest rsync start: $category/$dest_rel ($mp4_count mp4, bwlimit=${bwlimit}kB/s)"
  ionice -c 3 rsync -r --inplace --remove-source-files --exclude='.*.tmp.*' "--bwlimit=$bwlimit" --info=progress2 -- "$stage_dir/" "$dest_s3/"
  find "$stage_dir" -depth -type d -empty -delete
  log_msg "ingest finished: $category/$dest_rel (processed=$processed)"
}

subcmd="${1:-help}"
shift || true
case "$subcmd" in
  help|--help|-h) usage ;;
  status) cmd_status "$@" ;;
  ls) cmd_ls "$@" ;;
  log) cmd_log "$@" ;;
  verify) cmd_verify "$@" ;;
  probe) cmd_probe "$@" ;;
  swap) cmd_swap "$@" ;;
  remux) cmd_encode remux "$@" ;;
  transcode) cmd_encode transcode "$@" ;;
  ingest) cmd_ingest "$@" ;;
  *) die "Unknown command: $subcmd (run 'cinemistou-media help')" ;;
esac

