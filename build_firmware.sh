#!/usr/bin/env bash

set -e
INFO="\e[1;36m"
ENDCOLOR="\e[0m"
F469_DISABLE_QSPI="${F469_DISABLE_QSPI:-0}"
case "$F469_DISABLE_QSPI" in
  0) RELEASE_DIR="release" ;;
  1) RELEASE_DIR="release/defective-qspi"
     echo "Building experimental firmware for boards with defective QSPI." >&2 ;;
  *) echo "F469_DISABLE_QSPI must be 0 or 1" >&2; exit 1 ;;
esac

usage() {
  echo "Usage: $0 [all|release|main|bootloader|assemble|nobootloader|sign|hash|ownership] ..."
  exit 1
}

# If no args, default to "all"
if [ $# -eq 0 ]; then
  ACTIONS=("all")
else
  ACTIONS=("$@")
fi

if [ "$F469_DISABLE_QSPI" = 1 ]; then
  for action in "${ACTIONS[@]}"; do
    case "$action" in
      all|release|sign)
        echo "Experimental QSPI fallback supports unsigned builds only. Use nobootloader or main bootloader assemble." >&2
        exit 1 ;;
    esac
  done
fi

firmware_build_record() {
  printf '%s\n' "$F469_DISABLE_QSPI"
  sha256sum ./bin/specter-diy.hex
}

run_main() {
  echo -e "${INFO}
══════════════════════ Building main firmware ═════════════════════════════
${ENDCOLOR}"
  # Release firmware must not embed clone-local git metadata (remote URL, branch
  # or commit), otherwise two builders of the same source produce different
  # frozen modules and different firmware hashes. See tools/embed_git_info.py.
  export SPECTER_REPRODUCIBLE_BUILD=1
  rm -f ./bin/f469-qspi-mode
  make clean
  make disco USE_DBOOT=1 F469_DISABLE_QSPI="$F469_DISABLE_QSPI"
  firmware_build_record > ./bin/f469-qspi-mode
}

run_bootloader() {
  echo -e "${INFO}
═════════════════════ Building secure bootloader ══════════════════════════
${ENDCOLOR}"
  cd bootloader
  make clean
  make stm32f469disco READ_PROTECTION=1 WRITE_PROTECTION=1
  cd -
}

run_assemble() {
  echo -e "${INFO}
══════════════════════ Assembling final binaries ══════════════════════════
${ENDCOLOR}"

  # --- Dependency checks ---
  REQUIRED_FILES=(
    "./bin/specter-diy.hex"
    "./bootloader/build/stm32f469disco/startup/release/startup.hex"
    "./bootloader/build/stm32f469disco/bootloader/release/bootloader.hex"
  )

  MISSING=0
  for f in "${REQUIRED_FILES[@]}"; do
    if [ ! -f "$f" ]; then
      echo -e "\e[1;31mERROR:\e[0m Required file missing: $f"
      MISSING=1
    fi
  done

  if [ "$MISSING" -eq 1 ]; then
    echo -e "\nOne or more required components were not built."
    echo -e "Please run: \e[1m./build_firmware.sh main bootloader\e[0m\n"
    exit 1
  fi
  # ---------------------------

  if [ ! -f ./bin/f469-qspi-mode ] ||
     [ "$(cat ./bin/f469-qspi-mode)" != "$(firmware_build_record)" ]; then
    echo "Firmware does not match the recorded QSPI build; run main with the same F469_DISABLE_QSPI value first." >&2
    exit 1
  fi


  mkdir -p "$RELEASE_DIR"

  python3 ./bootloader/tools/make-initial-firmware.py \
    -s ./bootloader/build/stm32f469disco/startup/release/startup.hex \
    -b ./bootloader/build/stm32f469disco/bootloader/release/bootloader.hex \
    -f ./bin/specter-diy.hex \
    -bin "$RELEASE_DIR/initial_firmware.bin"
  echo -e "Initial firmware saved to $RELEASE_DIR/initial_firmware.bin"

  python3 ./bootloader/tools/upgrade-generator.py gen \
    -f ./bin/specter-diy.hex \
    -b ./bootloader/build/stm32f469disco/bootloader/release/bootloader.hex \
    -p stm32f469disco \
    "$RELEASE_DIR/specter_upgrade.bin"

  cp "$RELEASE_DIR/specter_upgrade.bin" "$RELEASE_DIR/specter_upgrade_unsigned.bin"
  echo "Unsigned upgrade file saved to $RELEASE_DIR/specter_upgrade_unsigned.bin"

  HASH=$(python3 ./bootloader/tools/upgrade-generator.py message "$RELEASE_DIR/specter_upgrade.bin")
  echo "
╔════════════════════════════════════════════════════════════════════════════════╗
║                        Message to sign with vendor keys:                       ║
║                                                                                ║
║    ${HASH}    ║
║                                                                                ║
╚════════════════════════════════════════════════════════════════════════════════╝
"
}

run_nobootloader() {
  echo -e "${INFO}
═════════════════════ Building firmware without bootloader ════════════════
${ENDCOLOR}"

  # Same deterministic provenance as the bootloader release build.
  export SPECTER_REPRODUCIBLE_BUILD=1
  rm -f ./bin/f469-qspi-mode
  mkdir -p "$RELEASE_DIR"
  make clean
  make disco F469_DISABLE_QSPI="$F469_DISABLE_QSPI"
  cp ./bin/specter-diy.bin "$RELEASE_DIR/disco-nobootloader.bin"
  cp ./bin/specter-diy.hex "$RELEASE_DIR/disco-nobootloader.hex"
  echo -e "Firmware without bootloader saved to $RELEASE_DIR/disco-nobootloader.{bin,hex}"
  echo -e "The BIN image can be flashed directly to a development board without the secure bootloader."
}

run_sign() {
  echo -e "${INFO}
═════════════════════ Adding signature to the binary ══════════════════════
${ENDCOLOR}"

  # --- Dependency checks ---
  REQUIRED_FILES=(
    "$RELEASE_DIR/specter_upgrade.bin"
  )

  MISSING=0
  for f in "${REQUIRED_FILES[@]}"; do
    if [ ! -f "$f" ]; then
      echo -e "\e[1;31mERROR:\e[0m Required file missing: $f"
      MISSING=1
    fi
  done

  if [ "$MISSING" -eq 1 ]; then
    echo -e "\nOne or more required components were not built."
    echo -e "Please run: \e[1m./build_firmware.sh assemble\e[0m\n"
    exit 1
  fi
  # ---------------------------

  while true; do
    echo "Provide a signature to add to the upgrade file, or just hit enter to stop."
    read -r SIGNATURE
    if [ -z "$SIGNATURE" ]; then
      break
    fi
    python3 ./bootloader/tools/upgrade-generator.py import-sig -s "$SIGNATURE" "$RELEASE_DIR/specter_upgrade.bin"
    echo "Signature added: ${SIGNATURE}"
  done
}

run_hash() {
  echo -e "${INFO}
═════════════════════════ Hashes of the binaries: ═════════════════════════
${ENDCOLOR}"

  mkdir -p "$RELEASE_DIR"
  cd "$RELEASE_DIR"
  sha256sum *.bin > sha256.txt
  cat sha256.txt
  echo "
Hashes saved to $RELEASE_DIR/sha256.txt file.
"
  cd -
}

fix_ownership() {
  echo -e "${INFO}
═════════════════════════ Fixing file ownership ═══════════════════════════
${ENDCOLOR}"

  if [ -n "$HOST_UID" ] && [ -n "$HOST_GID" ]; then
    chown -R "$HOST_UID:$HOST_GID" bin 2>/dev/null || true
    chown -R "$HOST_UID:$HOST_GID" release 2>/dev/null || true
    chown -R "$HOST_UID:$HOST_GID" f469-disco/micropython/mpy-cross 2>/dev/null || true
    chown -R "$HOST_UID:$HOST_GID" bootloader 2>/dev/null || true
    echo "File ownership changed to local user/group"
  else
    echo "Skipping fix_ownership: HOST_UID and HOST_GID not set."
  fi
}

# Map action_name to function
dispatch() {
  case "$1" in
    all)
      run_main
      run_bootloader
      run_assemble
      run_sign
      run_nobootloader
      run_hash
      fix_ownership
      ;;
    release)
      run_main
      run_bootloader
      run_assemble
      run_sign
      run_hash
      fix_ownership
      ;;
    main)          run_main ;;
    bootloader)    run_bootloader ;;
    assemble)      run_assemble ;;
    nobootloader)  run_nobootloader ;;
    sign)          run_sign ;;
    hash)          run_hash ;;
    ownership)     fix_ownership ;;
    *) echo "Unknown action: $1"; usage ;;
  esac
}

# Execute requested actions in order
for action in "${ACTIONS[@]}"; do
  dispatch "$action"
done
