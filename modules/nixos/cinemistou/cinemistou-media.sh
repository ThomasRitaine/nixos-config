#!/usr/bin/env bash
set -euo pipefail

BASE="/home/app-manager/applications/cinemistou"
UPLOADER="$BASE/media-uploader"
S3="$BASE/media-s3"
DOWNLOADS_BOT="$BASE/qbittorrent-downloads/completed/cinemistou-bot"
DOWNLOADS_COMPLETED="$BASE/qbittorrent-downloads/completed"
LOG="$BASE/cinemistou-media.log"
INGEST_EXTRACT_DIR=""
INGEST_MANIFEST_FILE=""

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
    --delete-ext only deletes S3 originals that have a matching non-empty .mp4/.mkv in uploader.
  remux <series|movies> <name> [options]
    Lossless video copy (hvc1 if HEVC in mp4) + AAC audio + subs/fonts (auto-MKV for ASS+fonts).
    Options: [--langs auto|iso3-csv] [--container auto|mp4|mkv] [--audio-channels 2|keep]
             [--tonemap keep] [--cpus 1-8] [--test]
  transcode <series|movies> <name> [options]
    HEVC libx265 (default medium, crf 22, 8 CPUs) + AAC audio + subs/fonts (auto-MKV for ASS+fonts).
    Options: [--langs auto|iso3-csv] [--container auto|mp4|mkv] [--max-height 480-2160]
             [--tonemap sdr|keep] [--audio-channels 2|keep] [--preset fast|medium|slow]
             [--crf 18-28] [--cpus 1-8] [--test]
  ingest <movies|series> --src <rel> --dest <rel> --langs <iso3-csv> [options]
    Read-only ingest from qbittorrent-downloads/completed[/cinemistou-bot] into media-s3.
    Options: [--src-root bot|completed] [--container auto|mp4|mkv] [--max-height 1080]
             [--tonemap sdr|keep] [--mode auto|remux|transcode] [--audio-channels 2|keep]
             [--season N] [--episodes 5,7,11] [--replace-episode-matches] [--cpus 1-8]
             [--preset fast|medium|slow] [--crf 18-28] [--bwlimit 100-2500] [--dry-run]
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
  if (( 10#$val < min || 10#$val > max )); then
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

  if (( up_mp4 + up_mkv == 0 )); then
    die "No .mp4/.mkv files found in $up_dir"
  fi
  if (( up_zero > 0 )); then
    find "$up_dir" -type f -size 0
    die "Found $up_zero zero-byte file(s) in $up_dir"
  fi
  echo "OK: verification passed ($up_mp4 mp4, $up_mkv mkv, 0 zero-byte)"
}

probe_one() {
  local f="$1"
  echo "File: $(basename "$f") ($(du -h "$f" | cut -f1))"
  ffprobe -hide_banner -loglevel error \
    -show_entries format=duration,bit_rate \
    -show_entries stream=index,codec_type,codec_name,pix_fmt,color_primaries,color_transfer,color_space,channels,bit_rate:stream_tags=language:stream_side_data \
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

  local mp4_count mkv_count media_count zero_count
  mp4_count="$(count_ext "$src_dir" mp4)"
  mkv_count="$(count_ext "$src_dir" mkv)"
  media_count=$(( mp4_count + mkv_count ))
  zero_count="$(find "$src_dir" -type f -size 0 | wc -l | tr -d '[:space:]')"
  (( media_count >= 1 )) || die "No .mp4/.mkv files in $src_dir"
  (( zero_count == 0 )) || die "Found $zero_count zero-byte file(s) in $src_dir; aborting swap"

  local -a delete_dst_new=() delete_s3_old=() uploaded_src=() uploaded_dst=()
  local up_file up_rel
  while IFS= read -r -d $'\0' up_file; do
    up_rel="${up_file#"$src_dir"/}"
    uploaded_src+=("$up_file")
    uploaded_dst+=("$dst_dir/$up_rel")
  done < <(find "$src_dir" -type f -size +0c -print0 | sort -z)

  if [[ -n "$delete_ext" ]]; then
    local up_media rel rel_base s3_old matched=0
    while IFS= read -r -d $'\0' up_media; do
      rel="${up_media#"$src_dir"/}"
      rel_base="${rel%.*}"
      s3_old="$dst_dir/$rel_base.$delete_ext"
      if [[ "$s3_old" != "$dst_dir/$rel" && ! -f "$src_dir/$rel_base.$delete_ext" && -f "$s3_old" ]]; then
        if (( dry_run == 1 )); then
          echo "[dry-run] Would delete: $s3_old"
        else
          delete_dst_new+=("$dst_dir/$rel")
          delete_s3_old+=("$s3_old")
        fi
        matched=$(( matched + 1 ))
      fi
    done < <(find "$src_dir" -type f \( -name '*.mp4' -o -name '*.mkv' \) -size +0c -print0 | sort -z)
    log_msg "swap $category/$name: matched $matched .$delete_ext file(s) for post-upload deletion (dry_run=$dry_run)"
  fi

  # Omit --remove-source-files so a partial failure leaves sources intact for retry reconciliation.
  local rsync_args=(
    -r --inplace
    "--bwlimit=$bwlimit"
    --info=progress2
  )
  if (( dry_run == 1 )); then
    rsync_args+=(--dry-run)
  fi

  log_msg "swap start: $category/$name ($mp4_count mp4, $mkv_count mkv, bwlimit=${bwlimit}kB/s, dry_run=$dry_run)"
  ionice -c 3 rsync "${rsync_args[@]}" -- "$src_dir/" "$dst_dir/"

  if (( dry_run == 0 )); then
    if (( ${#delete_s3_old[@]} > 0 )); then
      local i deleted=0
      for i in "${!delete_s3_old[@]}"; do
        if [[ -s "${delete_dst_new[$i]}" && -f "${delete_s3_old[$i]}" ]]; then
          rm -f -- "${delete_s3_old[$i]}"
          deleted=$(( deleted + 1 ))
        fi
      done
      log_msg "swap $category/$name: deleted $deleted .$delete_ext original(s) after upload"
    fi
    local j
    for j in "${!uploaded_src[@]}"; do
      if [[ -s "${uploaded_dst[$j]}" && -f "${uploaded_src[$j]}" ]]; then
        rm -f -- "${uploaded_src[$j]}"
      fi
    done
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

strip_srt_font_tags() {
  local srt_file="$1"
  [[ -s "$srt_file" ]] || return 0
  sed -i -E -z 's/<\/?font([[:space:]][^>]*)?>//gi' -- "$srt_file"
}

normalize_lang_code() {
  case "${1,,}" in
    fre|fr|fra) printf 'fra\n' ;;
    en|eng) printf 'eng\n' ;;
    ja|jap|jpn) printf 'jpn\n' ;;
    ko|kor) printf 'kor\n' ;;
    es|spa) printf 'spa\n' ;;
    de|ger|deu) printf 'deu\n' ;;
    it|ita) printf 'ita\n' ;;
    *) printf '%s\n' "${1,,}" ;;
  esac
}

langs_csv_to_json() {
  local csv="${1,,}"
  local raw_arr=() norm_arr=() raw
  IFS=',' read -r -a raw_arr <<< "$csv"
  for raw in "${raw_arr[@]}"; do
    norm_arr+=("$(normalize_lang_code "$raw")")
  done
  printf '%s\n' "${norm_arr[@]}" | jq -R . | jq -s .
}

probe_media_meta() {
  local media_file="$1"
  local req_langs_json="$2"
  local auto_langs="${3:-0}"
  local probe_json
  probe_json="$(ffprobe -v error -print_format json -show_format -show_streams -- "$media_file")"
  printf '%s' "$probe_json" | jq -c \
    --argjson want "$req_langs_json" \
    --argjson auto_langs "$auto_langs" '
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
        elif ($t | test("(^|[^A-Z0-9])(ENGLISH|ENG|EN)([^A-Z0-9]|$)")) then "eng"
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
      def is_font_attachment($s):
        ($s.codec_type == "attachment") and (
          ((($s.codec_name // "") | ascii_downcase) as $cn | ($cn == "ttf" or $cn == "otf" or $cn == "woff" or $cn == "woff2")) or
          ((($s.tags.mimetype // "") | ascii_downcase) | test("font|truetype|opentype")) or
          ((($s.tags.filename // "") | ascii_downcase) | test("\\.(ttf|otf|ttc)$"))
        );
      (.streams // []) as $streams |
      (.format // {}) as $fmt |
      ([$streams[] | select(.codec_type == "video" and ((.disposition.attached_pic // 0) != 1))][0]
        // [$streams[] | select(.codec_type == "video")][0]
        // null) as $v |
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
      ([$subs[] | select(.codec == "ass" or .codec == "ssa")]) as $all_ass |
      ([$streams[] | select(is_font_attachment(.))]) as $font_atts |
      (($want + ["eng", "fra"]) | unique) as $ass_langs |
      (if $auto_langs == 1 then
        [$all_ass[] | .index]
      else
        ([$all_ass[] | select((.lang as $l | $ass_langs | index($l) != null) or .lang == "und") | .index]) as $filt_ass |
        if ($filt_ass | length) > 0 then $filt_ass else [$all_ass[] | .index] end
      end) as $ass_sub_indices |
      (if $auto_langs == 1 then
        [$subs[] | .index]
      else
        ($ass_sub_indices + ([$subs[] | select(.codec != "ass" and .codec != "ssa" and ((.lang as $l | $ass_langs | index($l) != null) or .lang == "und")) | .index])) | unique
      end) as $mkv_sub_indices |
      {
        has_video: ($v != null),
        v_index: ($v.index // 0),
        v_codec: (($v.codec_name // "") | ascii_downcase),
        v_width: ($v.width // 0),
        v_height: ($v.height // 0),
        v_transfer: (($v.color_transfer // "") | ascii_downcase),
        v_bitrate: (($v.bit_rate | tonumber?) // ($fmt.bit_rate | tonumber?) // 0),
        duration: (($fmt.duration | tonumber?) // ($v.duration | tonumber?) // 0),
        has_any_audio: (($audios | length) > 0),
        first_audio_lang: ($audios[0].lang // "und"),
        has_ass_sub: (($all_ass | length) > 0),
        has_font_attachments: (($font_atts | length) > 0),
        ass_sub_indices: $ass_sub_indices,
        mkv_sub_indices: $mkv_sub_indices,
        selected_audio: (
          if $auto_langs == 1 then
            reduce $audios[] as $a ([];
              if ($a.bad and any($audios[]; .lang == $a.lang and (.bad | not))) then .
              elif ($a.lang != "und" and any(.[]; .lang == $a.lang)) then .
              elif any(.[]; .index == $a.index) then .
              else . + [{index: $a.index, lang: $a.lang}] end
            )
          else
            reduce $want[] as $wl ([];
              if any(.[]; .lang == $wl) then .
              else
                ([ $audios[] | select(.lang == $wl and (.bad | not)) ][0]
                  // [ $audios[] | select(.lang == $wl) ][0]) as $hit |
                if $hit != null then . + [{index: $hit.index, lang: $wl}] else . end
              end
            )
          end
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
    '
}

check_duration_drift() {
  local src_dur="$1"
  local out_file="$2"
  local out_dur dur_ok
  out_dur="$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 -- "$out_file" | head -n 1 || echo 0)"
  dur_ok="$(jq -n --arg s "${src_dur:-0}" --arg o "${out_dur:-0}" '
    ($s | tonumber? // 0) as $sn |
    ($o | tonumber? // 0) as $on |
    if $sn <= 10 then true
    elif $on <= 0 then false
    else ((($on - $sn) | if . < 0 then -. else . end) / $sn) <= 0.03 end
  ')"
  if [[ "$dur_ok" != "true" ]]; then
    echo "src=${src_dur}s out=${out_dur}s"
    return 1
  fi
  return 0
}

build_vf_chain() {
  local needs_scale="$1" max_width="$2" max_height="$3" tonemap="$4" is_hdr="$5" v_transfer="$6"
  local vf_parts=()
  if (( needs_scale == 1 )); then
    vf_parts+=("scale='min(${max_width},iw)':'min(${max_height},ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2")
  fi
  if [[ "$tonemap" == "sdr" && "$is_hdr" -eq 1 ]]; then
    vf_parts+=("zscale=pin=bt2020:min=bt2020nc:tin=${v_transfer}:rin=tv:p=bt2020:m=bt2020nc:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p,sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL,sidedata=mode=delete:type=DYNAMIC_HDR_PLUS,sidedata=mode=delete:type=DOVI_RPU_BUFFER,sidedata=mode=delete:type=DOVI_METADATA,sidedata=mode=delete:type=DYNAMIC_HDR_VIVID,sidedata=mode=delete:type=AMBIENT_VIEWING_ENVIRONMENT,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv")
  elif [[ "$tonemap" == "keep" && "$is_hdr" -eq 1 ]]; then
    vf_parts+=("format=yuv420p10le")
  else
    vf_parts+=("format=yuv420p")
  fi
  local IFS=,
  printf '%s\n' "${vf_parts[*]}"
}

file_matches_episode() {
  local fname="$1"
  local target_ep="$2"
  local target_season="${3:-}"
  local stem="${fname%.*}"
  local s_pat="S[0-9]{1,2}"
  if [[ -n "$target_season" ]]; then
    s_pat="S0*${target_season}"
  fi
  if printf '%s\n' "$stem" | grep -Eiq "(^|[^A-Za-z0-9])${s_pat}([._ -]?E[0-9]{1,3})*[._ -]?E0*${target_ep}([^0-9]|$)"; then
    return 0
  fi
  local range_hit start_ep end_ep
  # Require explicit E prefix on range end, OR bare 1-2 digit number not followed by tag chars/dots.
  range_hit="$(printf '%s\n' "$stem" | grep -Eio "(^|[^A-Za-z0-9])${s_pat}[._ -]?E[0-9]{1,3}[[:space:]]*(-|–)[[:space:]]*(E[0-9]{1,3}([^0-9]|$)|[0-9]{1,2}(\.[^0-9]|\.[0-9]{3,4}p([^A-Za-z0-9]|$)|[^A-Za-z0-9.]|$))" | head -n 1 || true)"
  if [[ -n "$range_hit" ]]; then
    start_ep="$(printf '%s\n' "$range_hit" | sed -E 's/.*[Ee]([0-9]{1,3})[[:space:]]*(-|–)[[:space:]]*[Ee]?([0-9]{1,3}).*/\1/')"
    end_ep="$(printf '%s\n' "$range_hit" | sed -E 's/.*[Ee]([0-9]{1,3})[[:space:]]*(-|–)[[:space:]]*[Ee]?([0-9]{1,3}).*/\3/')"
    if [[ "$start_ep" =~ ^[0-9]+$ && "$end_ep" =~ ^[0-9]+$ ]]; then
      if (( 10#$end_ep >= 10#$start_ep && (10#$end_ep - 10#$start_ep) <= 10 && 10#$start_ep <= 10#$target_ep && 10#$target_ep <= 10#$end_ep )); then
        return 0
      fi
    fi
  fi
  return 1
}

extract_se_pair() {
  local fname="$1"
  local stem="${fname%.*}"
  # Refuse multi-episode filenames (e.g. S02E05-E06, S02E05E06, S02E04–06) so adjacent episodes are never deleted.
  if printf '%s\n' "$stem" | grep -Eiq '(^|[^A-Za-z0-9])S[0-9]{1,2}[._ -]?E[0-9]{1,3}[._ -]?E[0-9]{1,3}([^0-9]|$)'; then
    return 1
  fi
  if printf '%s\n' "$stem" | grep -Eiq '(^|[^A-Za-z0-9])S[0-9]{1,2}[._ -]?E[0-9]{1,3}[[:space:]]*(-|–)[[:space:]]*(E[0-9]{1,3}([^0-9]|$)|[0-9]{1,2}(\.[^0-9]|\.[0-9]{3,4}p([^A-Za-z0-9]|$)|[^A-Za-z0-9.]|$))'; then
    return 1
  fi
  local hit s_num e_num
  hit="$(printf '%s\n' "$stem" | grep -Eio '(^|[^A-Za-z0-9])S[0-9]{1,2}[._ -]?E[0-9]{1,3}([^0-9]|$)' | head -n 1 || true)"
  if [[ -z "$hit" ]]; then
    return 1
  fi
  s_num="$(printf '%s\n' "$hit" | sed -E 's/.*[Ss]([0-9]{1,2})[._ -]?[Ee]([0-9]{1,3}).*/\1/')"
  e_num="$(printf '%s\n' "$hit" | sed -E 's/.*[Ss]([0-9]{1,2})[._ -]?[Ee]([0-9]{1,3}).*/\2/')"
  printf '%d:%d\n' "$((10#$s_num))" "$((10#$e_num))"
}

choose_container() {
  local container_opt="$1" has_ass="$2" has_fonts="$3"
  if [[ "$container_opt" == "mkv" ]]; then
    printf 'mkv\n'
  elif [[ "$container_opt" == "auto" && "$has_ass" == "true" && "$has_fonts" == "true" ]]; then
    printf 'mkv\n'
  else
    printf 'mp4\n'
  fi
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
  local langs_opt="auto" container_opt="auto" max_height=0 audio_channels="2"
  local tonemap="keep"
  if [[ "$mode" == "transcode" ]]; then
    tonemap="sdr"
  fi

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
      --langs)
        shift
        langs_opt="${1:-}"
        ;;
      --container)
        shift
        container_opt="${1:-}"
        case "$container_opt" in
          auto|mp4|mkv) ;;
          *) die "--container must be 'auto', 'mp4', or 'mkv', got: $container_opt" ;;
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
      --max-height)
        [[ "$mode" == "transcode" ]] || die "--max-height is only valid for transcode"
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
        if [[ "$mode" == "remux" && "$tonemap" == "sdr" ]]; then
          die "--tonemap sdr is only valid for transcode"
        fi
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

  langs_opt="${langs_opt,,}"
  local auto_langs=0 req_langs_json="[]" default_und_lang="eng"
  if [[ "$langs_opt" == "auto" ]]; then
    auto_langs=1
  else
    if [[ ! "$langs_opt" =~ ^[a-z]{2,3}(,[a-z]{2,3})*$ ]]; then
      die "--langs must be 'auto' or comma-separated ISO-639 codes (e.g. 'eng,fra'), got: ${langs_opt:-<empty>}"
    fi
    req_langs_json="$(langs_csv_to_json "$langs_opt")"
    default_und_lang="$(printf '%s' "$req_langs_json" | jq -r '.[0] // "eng"')"
  fi

  local max_width=0
  if (( max_height > 0 )); then
    if (( max_height == 1080 )); then
      max_width=1920
    else
      max_width=$(( (max_height * 16) / 9 ))
    fi
  fi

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

  local processed=0 f rel rel_dir out_dir s3_dir base meta_json
  local v_index v_codec v_width v_height v_transfer src_dur is_hdr needs_scale
  local has_ass_sub has_font_attachments out_ext final_out tmp_out
  for f in "${files[@]}"; do
    rel="${f#"$src_root"/}"
    rel_dir="$(dirname "$rel")"
    out_dir="$(resolve_under "$UPLOADER" "$rel_dir")"
    s3_dir="$(dirname "$f")"
    base="$(basename "$f")"
    base="${base%.mkv}"
    base="${base%.mp4}"

    mkdir -p -- "$out_dir"
    if [[ "$container_opt" == "mp4" && -s "$out_dir/$base.mp4" ]]; then
      echo "Skipping (exists): $base.mp4"
      continue
    elif [[ "$container_opt" == "mkv" && -s "$out_dir/$base.mkv" ]]; then
      echo "Skipping (exists): $base.mkv"
      continue
    elif [[ "$container_opt" == "auto" && ( -s "$out_dir/$base.mp4" || -s "$out_dir/$base.mkv" ) ]]; then
      echo "Skipping (exists): $base"
      continue
    fi

    meta_json="$(probe_media_meta "$f" "$req_langs_json" "$auto_langs")"
    if [[ "$(printf '%s' "$meta_json" | jq -r '.has_video')" != "true" ]]; then
      die "ffprobe found no video stream in $f"
    fi

    v_index="$(printf '%s' "$meta_json" | jq -r '.v_index // 0')"
    v_codec="$(printf '%s' "$meta_json" | jq -r '.v_codec')"
    v_width="$(printf '%s' "$meta_json" | jq -r '.v_width')"
    v_height="$(printf '%s' "$meta_json" | jq -r '.v_height')"
    v_transfer="$(printf '%s' "$meta_json" | jq -r '.v_transfer')"
    src_dur="$(printf '%s' "$meta_json" | jq -r '.duration')"
    has_ass_sub="$(printf '%s' "$meta_json" | jq -r '.has_ass_sub')"
    has_font_attachments="$(printf '%s' "$meta_json" | jq -r '.has_font_attachments')"

    out_ext="$(choose_container "$container_opt" "$has_ass_sub" "$has_font_attachments")"
    final_out="$out_dir/$base.$out_ext"
    tmp_out="$out_dir/.$base.tmp.$out_ext"

    is_hdr=0
    if [[ "$v_transfer" == "smpte2084" || "$v_transfer" == "arib-std-b67" ]]; then
      is_hdr=1
    fi
    needs_scale=0
    if (( max_height > 0 && (v_height > max_height || v_width > max_width) )); then
      needs_scale=1
    fi

    local args=(-nostdin -y -hide_banner -loglevel warning -threads "$cpus" -i "$f" -map "0:$v_index")
    local sel_audio_count mapped_audio=0 i=0 a_idx a_lang has_any_audio
    sel_audio_count="$(printf '%s' "$meta_json" | jq -r '.selected_audio | length')"
    has_any_audio="$(printf '%s' "$meta_json" | jq -r '.has_any_audio')"

    if (( sel_audio_count > 0 )); then
      for (( i = 0; i < sel_audio_count; i++ )); do
        a_idx="$(printf '%s' "$meta_json" | jq -r ".selected_audio[$i].index")"
        a_lang="$(printf '%s' "$meta_json" | jq -r ".selected_audio[$i].lang")"
        args+=(-map "0:$a_idx")
        if [[ -n "$a_lang" && "$a_lang" != "und" ]]; then
          args+=("-metadata:s:a:$mapped_audio" "language=$a_lang")
        fi
        mapped_audio=$(( mapped_audio + 1 ))
      done
    elif [[ "$has_any_audio" == "true" ]]; then
      local first_audio_lang
      first_audio_lang="$(printf '%s' "$meta_json" | jq -r '.first_audio_lang // "und"')"
      if [[ "$auto_langs" -eq 0 && ( -z "$first_audio_lang" || "$first_audio_lang" == "und" ) ]]; then
        args+=(-map 0:a:0? "-metadata:s:a:0" "language=$default_und_lang")
      else
        args+=(-map 0:a:0?)
      fi
      mapped_audio=1
    fi

    if [[ "$mode" == "remux" ]]; then
      args+=(-c:v copy)
      if [[ "$out_ext" == "mp4" && "$v_codec" == "hevc" ]]; then
        args+=(-tag:v hvc1)
      fi
    else
      local vf_chain
      vf_chain="$(build_vf_chain "$needs_scale" "$max_width" "$max_height" "$tonemap" "$is_hdr" "$v_transfer")"
      args+=(-vf "$vf_chain" -c:v libx265 -crf "$crf" -preset "$preset" -x265-params "pools=$cpus")
      if [[ "$tonemap" == "sdr" && "$is_hdr" -eq 1 ]]; then
        args+=(-color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv)
      fi
      if [[ "$out_ext" == "mp4" ]]; then
        args+=(-tag:v hvc1)
      fi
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

    local tmp_en_srt="" final_en_srt="" tmp_fr_srt="" final_fr_srt=""
    local s_eng_idx="" s_eng_codec="" s_fre_idx="" s_fre_codec=""
    if [[ "$out_ext" == "mkv" ]]; then
      local mkv_sub_count mkv_sub_idx
      mkv_sub_count="$(printf '%s' "$meta_json" | jq -r '.mkv_sub_indices | length')"
      for (( i = 0; i < mkv_sub_count; i++ )); do
        mkv_sub_idx="$(printf '%s' "$meta_json" | jq -r ".mkv_sub_indices[$i]")"
        args+=(-map "0:$mkv_sub_idx")
      done
      if (( mkv_sub_count > 0 )); then
        args+=(-c:s copy)
      fi
      if [[ "$has_font_attachments" == "true" ]]; then
        args+=(-map 0:t? -c:t copy)
      fi
      args+=(-f matroska "$tmp_out")
    else
      args+=(-movflags +faststart -f mp4 "$tmp_out")
      s_eng_idx="$(printf '%s' "$meta_json" | jq -r '.sub_eng.index // empty')"
      s_eng_codec="$(printf '%s' "$meta_json" | jq -r '.sub_eng.codec // empty')"
      s_fre_idx="$(printf '%s' "$meta_json" | jq -r '.sub_fra.index // empty')"
      s_fre_codec="$(printf '%s' "$meta_json" | jq -r '.sub_fra.codec // empty')"

      if [[ -n "$s_eng_idx" && ! -f "$s3_dir/$base.en.srt" && ! -f "$s3_dir/$base.eng.srt" && ! -s "$out_dir/$base.en.srt" ]]; then
        tmp_en_srt="$out_dir/.$base.en.tmp.srt"
        final_en_srt="$out_dir/$base.en.srt"
        if [[ "$s_eng_codec" == "subrip" || "$s_eng_codec" == "srt" ]]; then
          args+=(-map "0:$s_eng_idx" -c:s copy "$tmp_en_srt")
        else
          args+=(-map "0:$s_eng_idx" -c:s srt "$tmp_en_srt")
        fi
      fi
      if [[ -n "$s_fre_idx" && ! -f "$s3_dir/$base.fr.srt" && ! -f "$s3_dir/$base.fre.srt" && ! -f "$s3_dir/$base.fra.srt" && ! -s "$out_dir/$base.fr.srt" ]]; then
        tmp_fr_srt="$out_dir/.$base.fr.tmp.srt"
        final_fr_srt="$out_dir/$base.fr.srt"
        if [[ "$s_fre_codec" == "subrip" || "$s_fre_codec" == "srt" ]]; then
          args+=(-map "0:$s_fre_idx" -c:s copy "$tmp_fr_srt")
        else
          args+=(-map "0:$s_fre_idx" -c:s srt "$tmp_fr_srt")
        fi
      fi
    fi

    log_msg "$mode start: $base (out=$out_ext, v=$v_codec ${v_width}x${v_height} hdr=$is_hdr, cpus=$cpus, langs=$langs_opt, audio_mapped=$mapped_audio, ass=$has_ass_sub, fonts=$has_font_attachments)"
    if ! nice -n 15 ionice -c 3 ffmpeg "${args[@]}" 2>>"$LOG"; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      log_msg "$mode FAILED: $base"
      exit 1
    fi

    if [[ ! -s "$tmp_out" ]]; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      die "Output .$out_ext is empty: $base"
    fi

    local drift_info
    if ! drift_info="$(check_duration_drift "$src_dur" "$tmp_out")"; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      log_msg "$mode FAILED (duration drift): $base ($drift_info)"
      die "Duration check failed for $base ($drift_info, >3% drift)"
    fi

    mv -f -- "$tmp_out" "$final_out"
    if [[ -n "$tmp_en_srt" && -s "$tmp_en_srt" ]]; then
      strip_srt_font_tags "$tmp_en_srt"
      mv -f -- "$tmp_en_srt" "$final_en_srt"
    elif [[ -n "$tmp_en_srt" ]]; then
      rm -f -- "$tmp_en_srt"
    fi
    if [[ -n "$tmp_fr_srt" && -s "$tmp_fr_srt" ]]; then
      strip_srt_font_tags "$tmp_fr_srt"
      mv -f -- "$tmp_fr_srt" "$final_fr_srt"
    elif [[ -n "$tmp_fr_srt" ]]; then
      rm -f -- "$tmp_fr_srt"
    fi

    log_msg "$mode done: $base ($(du -h "$f" | cut -f1) -> $(du -h "$final_out" | cut -f1))"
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

  local src_root_opt="bot" src_rel="" dest_rel="" langs_csv="" max_height=1080 tonemap="sdr" mode="auto"
  local container_opt="auto" target_season="" episodes_csv="" replace_episode_matches=0
  local audio_channels="2" cpus=8 preset="medium" crf=22 bwlimit=1800 dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      --src-root)
        shift
        src_root_opt="${1:-}"
        case "$src_root_opt" in
          bot|completed) ;;
          *) die "--src-root must be 'bot' or 'completed', got: $src_root_opt" ;;
        esac
        ;;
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
      --container)
        shift
        container_opt="${1:-}"
        case "$container_opt" in
          auto|mp4|mkv) ;;
          *) die "--container must be 'auto', 'mp4', or 'mkv', got: $container_opt" ;;
        esac
        ;;
      --season)
        shift
        target_season="${1:-}"
        validate_int_range "--season" "$target_season" 1 99
        ;;
      --episodes)
        shift
        episodes_csv="${1:-}"
        ;;
      --replace-episode-matches)
        replace_episode_matches=1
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
  if [[ -n "$target_season" ]]; then
    [[ "$category" == "series" ]] || die "--season is only valid for series"
    target_season="$((10#$target_season))"
  fi
  local req_episodes=()
  if [[ -n "$episodes_csv" ]]; then
    [[ "$category" == "series" ]] || die "--episodes is only valid for series"
    if [[ ! "$episodes_csv" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]]; then
      die "--episodes must be comma-separated positive integers (e.g. '5,7,11'), got: $episodes_csv"
    fi
    IFS=',' read -r -a req_episodes <<< "$episodes_csv"
  fi
  if (( replace_episode_matches == 1 )); then
    [[ "$category" == "series" ]] || die "--replace-episode-matches is only valid for series"
  fi
  if (( dry_run == 0 )); then
    require_s3_mounted
  fi

  local src_root_dir="$DOWNLOADS_BOT"
  if [[ "$src_root_opt" == "completed" ]]; then
    src_root_dir="$DOWNLOADS_COMPLETED"
  fi
  local src_path stage_dir dest_s3
  src_path="$(resolve_under "$src_root_dir" "$src_rel")"
  stage_dir="$(resolve_under "$UPLOADER" "$dest_rel")"
  dest_s3="$(resolve_under "$S3/$category" "$dest_rel")"
  [[ "$src_path" != "$src_root_dir" ]] || die "Source path must name an entry inside $src_root_dir, got: $src_rel"
  if [[ "$src_root_opt" == "completed" && "$src_path" == "$DOWNLOADS_BOT" ]]; then
    die "Use --src-root bot for entries inside $DOWNLOADS_BOT"
  fi
  [[ -e "$src_path" ]] || die "Source path not found under $src_root_dir: $src_rel"

  local req_langs_json default_und_lang
  req_langs_json="$(langs_csv_to_json "$langs_csv")"
  default_und_lang="$(printf '%s' "$req_langs_json" | jq -r '.[0] // "eng"')"

  # Read-only discovery: NEVER modify, move, or delete files under $src_root_dir.
  local scan_root="$src_path"
  INGEST_EXTRACT_DIR=""
  INGEST_MANIFEST_FILE=""
  cleanup_ingest() {
    if [[ -n "${INGEST_EXTRACT_DIR:-}" && -d "${INGEST_EXTRACT_DIR}" ]]; then
      rm -rf -- "$INGEST_EXTRACT_DIR"
    fi
    if [[ -n "${INGEST_MANIFEST_FILE:-}" && -f "${INGEST_MANIFEST_FILE}" ]]; then
      rm -f -- "$INGEST_MANIFEST_FILE"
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

  if (( ${#req_episodes[@]} > 0 )); then
    local filtered=() ep matched_any f_cand f_base
    for ep in "${req_episodes[@]}"; do
      matched_any=0
      for f_cand in "${files[@]}"; do
        f_base="$(basename -- "$f_cand")"
        if file_matches_episode "$f_base" "$ep" "$target_season"; then
          matched_any=1
          local already=0 existing_f
          for existing_f in "${filtered[@]}"; do
            if [[ "$existing_f" == "$f_cand" ]]; then
              already=1
              break
            fi
          done
          if (( already == 0 )); then
            filtered+=("$f_cand")
          fi
        fi
      done
      if (( matched_any == 0 )); then
        die "Requested episode E$ep not found in discovered video files under $src_path"
      fi
    done
    files=("${filtered[@]}")
  fi

  local multi_file=0
  if (( ${#files[@]} > 1 )); then
    multi_file=1
  fi

  local f rel rel_dir out_dir base out_ext final_out tmp_out
  local meta_json
  local v_codec v_width v_height v_transfer v_bitrate src_dur
  local has_ass_sub has_font_attachments
  local is_hdr needs_scale needs_codec high_bitrate chosen_mode
  local dry_run_outputs=()
  local staged_relpaths=()
  local rsync_relpaths=()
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
      rel_dir="$(dirname -- "$rel")"
      if [[ "$rel_dir" == "." ]]; then
        out_dir="$stage_dir"
      else
        out_dir="$(resolve_under "$stage_dir" "$rel_dir")"
      fi
    else
      out_dir="$stage_dir"
    fi

    base="$(basename -- "$f")"
    base="${base%.*}"

    if (( dry_run == 0 )); then
      mkdir -p -- "$out_dir"
    fi

    meta_json="$(probe_media_meta "$f" "$req_langs_json" 0)"

    if [[ "$(printf '%s' "$meta_json" | jq -r '.has_video')" != "true" ]]; then
      die "ffprobe found no video stream in $f"
    fi

    local v_index
    v_index="$(printf '%s' "$meta_json" | jq -r '.v_index // 0')"
    v_codec="$(printf '%s' "$meta_json" | jq -r '.v_codec')"
    v_width="$(printf '%s' "$meta_json" | jq -r '.v_width')"
    v_height="$(printf '%s' "$meta_json" | jq -r '.v_height')"
    v_transfer="$(printf '%s' "$meta_json" | jq -r '.v_transfer')"
    v_bitrate="$(printf '%s' "$meta_json" | jq -r '.v_bitrate | floor')"
    src_dur="$(printf '%s' "$meta_json" | jq -r '.duration')"
    has_ass_sub="$(printf '%s' "$meta_json" | jq -r '.has_ass_sub')"
    has_font_attachments="$(printf '%s' "$meta_json" | jq -r '.has_font_attachments')"

    out_ext="$(choose_container "$container_opt" "$has_ass_sub" "$has_font_attachments")"
    final_out="$out_dir/$base.$out_ext"
    tmp_out="$out_dir/.$base.tmp.$out_ext"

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

    local args=(-nostdin -y -hide_banner -loglevel warning -threads "$cpus" -i "$f" -map "0:$v_index")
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
        args+=(-map 0:a:0? "-metadata:s:a:0" "language=$default_und_lang")
      else
        args+=(-map 0:a:0?)
      fi
      mapped_audio=1
    fi

    if [[ "$chosen_mode" == "remux" ]]; then
      args+=(-c:v copy)
      if [[ "$out_ext" == "mp4" && "$v_codec" == "hevc" ]]; then
        args+=(-tag:v hvc1)
      fi
    else
      local vf_chain
      vf_chain="$(build_vf_chain "$needs_scale" "$max_width" "$max_height" "$tonemap" "$is_hdr" "$v_transfer")"
      args+=(-vf "$vf_chain" -c:v libx265 -crf "$crf" -preset "$preset" -x265-params "pools=$cpus")
      if [[ "$tonemap" == "sdr" && "$is_hdr" -eq 1 ]]; then
        args+=(-color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv)
      fi
      if [[ "$out_ext" == "mp4" ]]; then
        args+=(-tag:v hvc1)
      fi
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

    local s_eng_idx="" s_eng_codec="" s_fre_idx="" s_fre_codec=""
    local tmp_en_srt="" final_en_srt="" tmp_fr_srt="" final_fr_srt=""
    if [[ "$out_ext" == "mkv" ]]; then
      local mkv_sub_count mkv_sub_idx
      mkv_sub_count="$(printf '%s' "$meta_json" | jq -r '.mkv_sub_indices | length')"
      for (( i = 0; i < mkv_sub_count; i++ )); do
        mkv_sub_idx="$(printf '%s' "$meta_json" | jq -r ".mkv_sub_indices[$i]")"
        args+=(-map "0:$mkv_sub_idx")
      done
      if (( mkv_sub_count > 0 )); then
        args+=(-c:s copy)
      fi
      if [[ "$has_font_attachments" == "true" ]]; then
        args+=(-map 0:t? -c:t copy)
      fi
      args+=(-f matroska "$tmp_out")
    else
      args+=(-movflags +faststart -f mp4 "$tmp_out")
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
    fi

    if (( dry_run == 1 )); then
      dry_run_outputs+=("$final_out")
      echo "[dry-run] $base: mode=$chosen_mode out=$out_ext (v=$v_codec ${v_width}x${v_height} hdr=$is_hdr br=$v_bitrate ass=$has_ass_sub fonts=$has_font_attachments) langs=$langs_csv audio_mapped=$mapped_audio s_en=${s_eng_idx:-none} s_fr=${s_fre_idx:-none}"
      echo "[dry-run] ffmpeg ${args[*]}"
      processed=$(( processed + 1 ))
      continue
    fi

    if [[ -s "$final_out" ]]; then
      echo "Skipping (exists): $base.$out_ext"
      staged_relpaths+=("${final_out#"$stage_dir"/}")
      rsync_relpaths+=("${final_out#"$stage_dir"/}")
      if [[ -s "$out_dir/$base.en.srt" ]]; then
        rsync_relpaths+=("${out_dir#"$stage_dir"}/$base.en.srt")
        rsync_relpaths[-1]="${rsync_relpaths[-1]#/}"
      fi
      if [[ -s "$out_dir/$base.fr.srt" ]]; then
        rsync_relpaths+=("${out_dir#"$stage_dir"}/$base.fr.srt")
        rsync_relpaths[-1]="${rsync_relpaths[-1]#/}"
      fi
      processed=$(( processed + 1 ))
      continue
    fi

    log_msg "ingest $chosen_mode start: $base (out=$out_ext, v=$v_codec ${v_width}x${v_height} hdr=$is_hdr, langs=$langs_csv, mapped_audio=$mapped_audio, ass=$has_ass_sub, fonts=$has_font_attachments)"
    if ! nice -n 15 ionice -c 3 ffmpeg "${args[@]}" 2>>"$LOG"; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      log_msg "ingest FAILED: $base"
      exit 1
    fi

    if [[ ! -s "$tmp_out" ]]; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      die "Output .$out_ext is empty: $base"
    fi

    local drift_info
    if ! drift_info="$(check_duration_drift "$src_dur" "$tmp_out")"; then
      rm -f -- "$tmp_out" ${tmp_en_srt:+"$tmp_en_srt"} ${tmp_fr_srt:+"$tmp_fr_srt"}
      die "Duration check failed for $base ($drift_info, >3% drift)"
    fi

    mv -f -- "$tmp_out" "$final_out"
    staged_relpaths+=("${final_out#"$stage_dir"/}")
    rsync_relpaths+=("${final_out#"$stage_dir"/}")
    if [[ -n "$tmp_en_srt" && -s "$tmp_en_srt" ]]; then
      strip_srt_font_tags "$tmp_en_srt"
      mv -f -- "$tmp_en_srt" "$final_en_srt"
      rsync_relpaths+=("${final_en_srt#"$stage_dir"/}")
    elif [[ -n "$tmp_en_srt" ]]; then
      rm -f -- "$tmp_en_srt"
    fi
    if [[ -n "$tmp_fr_srt" && -s "$tmp_fr_srt" ]]; then
      strip_srt_font_tags "$tmp_fr_srt"
      mv -f -- "$tmp_fr_srt" "$final_fr_srt"
      rsync_relpaths+=("${final_fr_srt#"$stage_dir"/}")
    elif [[ -n "$tmp_fr_srt" ]]; then
      rm -f -- "$tmp_fr_srt"
    fi

    log_msg "ingest done: $base ($(du -h -- "$f" | cut -f1) -> $(du -h -- "$final_out" | cut -f1))"
    processed=$(( processed + 1 ))
  done

  if (( dry_run == 1 )); then
    if (( replace_episode_matches == 1 )) && [[ -d "$dest_s3" ]]; then
      local dro dro_rel dro_dir dro_se ex_file ex_se
      for dro in "${dry_run_outputs[@]}"; do
        dro_rel="${dro#"$stage_dir"/}"
        dro_dir="$(dirname -- "$dro_rel")"
        dro_se="$(extract_se_pair "$(basename -- "$dro")" || true)"
        [[ -n "$dro_se" ]] || continue
        local search_dir="$dest_s3"
        if [[ "$dro_dir" != "." ]]; then
          search_dir="$(resolve_under "$dest_s3" "$dro_dir")"
        fi
        [[ -d "$search_dir" ]] || continue
        while IFS= read -r -d $'\0' ex_file; do
          ex_se="$(extract_se_pair "$(basename -- "$ex_file")" || true)"
          if [[ "$ex_se" == "$dro_se" && "$ex_file" != "$dest_s3/$dro_rel" ]]; then
            echo "[dry-run] Would delete existing matching episode ($dro_se): $ex_file"
          fi
        done < <(find "$search_dir" -maxdepth 1 -type f \( -iname '*.mp4' -o -iname '*.mkv' -o -iname '*.m4v' -o -iname '*.avi' \) -print0 | sort -z)
      done
    fi
    echo "[dry-run] Would rsync $stage_dir/ -> $dest_s3/ (bwlimit=${bwlimit}kB/s)"
    return 0
  fi

  find "$stage_dir" -type f -name '.*.tmp.*' -delete
  local mp4_count=0 mkv_count=0 st_rel st_path
  for st_rel in "${staged_relpaths[@]}"; do
    st_path="$stage_dir/$st_rel"
    [[ -s "$st_path" ]] || die "Staged output missing or zero-byte: $st_rel"
    case "$st_rel" in
      *.mp4) mp4_count=$(( mp4_count + 1 )) ;;
      *.mkv) mkv_count=$(( mkv_count + 1 )) ;;
    esac
  done
  (( mp4_count + mkv_count >= 1 )) || die "No .mp4/.mkv files produced in $stage_dir"
  for st_rel in "${rsync_relpaths[@]}"; do
    [[ -s "$stage_dir/$st_rel" ]] || die "Staged file missing or zero-byte: $st_rel"
  done

  mkdir -p -- "$dest_s3"

  INGEST_MANIFEST_FILE="$(mktemp)"
  printf '%s\0' "${rsync_relpaths[@]}" > "$INGEST_MANIFEST_FILE"

  log_msg "ingest rsync start: $category/$dest_rel ($mp4_count mp4, $mkv_count mkv, bwlimit=${bwlimit}kB/s)"
  if ! ionice -c 3 rsync -r --inplace --remove-source-files --from0 "--files-from=$INGEST_MANIFEST_FILE" "--bwlimit=$bwlimit" --info=progress2 -- "$stage_dir/" "$dest_s3/"; then
    rm -f -- "$INGEST_MANIFEST_FILE"
    INGEST_MANIFEST_FILE=""
    die "rsync failed for $category/$dest_rel; old S3 episodes were left untouched"
  fi
  rm -f -- "$INGEST_MANIFEST_FILE"
  INGEST_MANIFEST_FILE=""

  # Delete matched old S3 episodes ONLY AFTER rsync succeeded and replacements exist non-empty in S3.
  if (( replace_episode_matches == 1 )); then
    local st_dir st_se target_dir ex_file ex_se removed=0
    for st_rel in "${staged_relpaths[@]}"; do
      [[ -s "$dest_s3/$st_rel" ]] || die "Uploaded replacement missing/empty in S3: $dest_s3/$st_rel"
      st_dir="$(dirname -- "$st_rel")"
      st_se="$(extract_se_pair "$(basename -- "$st_rel")" || true)"
      [[ -n "$st_se" ]] || continue
      target_dir="$dest_s3"
      if [[ "$st_dir" != "." ]]; then
        target_dir="$(resolve_under "$dest_s3" "$st_dir")"
      fi
      [[ -d "$target_dir" ]] || continue
      while IFS= read -r -d $'\0' ex_file; do
        ex_se="$(extract_se_pair "$(basename -- "$ex_file")" || true)"
        if [[ "$ex_se" == "$st_se" && "$ex_file" != "$dest_s3/$st_rel" ]]; then
          log_msg "ingest replace-episode-matches delete ($st_se): $ex_file"
          rm -f -- "$ex_file"
          removed=$(( removed + 1 ))
        fi
      done < <(find "$target_dir" -maxdepth 1 -type f \( -iname '*.mp4' -o -iname '*.mkv' -o -iname '*.m4v' -o -iname '*.avi' \) -print0 | sort -z)
    done
    log_msg "ingest replace-episode-matches: removed $removed old file(s) under $category/$dest_rel"
  fi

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

