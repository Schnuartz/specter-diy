#!/usr/bin/env bash
# Offline orchestration tests. Docker is mocked; no real firmware is produced.
set -euo pipefail
script="$(cd "$(dirname "$0")/.." && pwd)/build-production-firmware.sh"
repo_root="$(cd "$(dirname "$script")/.." && pwd)"
workflow="$repo_root/.github/workflows/reproducible-build.yml"
contract="$repo_root/.github/workflows/production-build-contract.yml"
grep -Fq 'working-directory: source' "$workflow"
grep -Fq 'bash "$GITHUB_WORKSPACE/trusted/tools/build-production-firmware.sh" --prepare' "$workflow"
grep -Fq 'release/meta/production-pubkeys.sha256' "$workflow"
if grep -Fq 'source/release/meta/production-pubkeys.sha256' "$workflow"; then
  echo "Summary path must be relative to source/ working directory" >&2
  exit 1
fi
grep -Fq 'bash "$GITHUB_WORKSPACE/trusted/tools/build-production-firmware.sh"' "$workflow"
grep -Fq -- '--network none' "$workflow"
grep -Fq -- '-v "$PWD:/app:ro"' "$workflow"
grep -Fq 'run: bash -n tools/build-production-firmware.sh' "$contract"
grep -Fq 'run: bash -n tools/tests/test_production_build.sh' "$contract"
grep -Fq 'name: Verify pre-sign artifacts after metadata write' "$workflow"
grep -Fq 'sha256sum --check sha256.presign.txt' "$workflow"
grep -Fq 'python3 "$GITHUB_WORKSPACE/trusted/bootloader/tools/parse_pubkeys.py"' "$workflow"
trusted_checkout_line="$(grep -nF 'name: Checkout trusted build orchestration' "$workflow" | cut -d: -f1)"
trusted_checkout_end=$((trusted_checkout_line + 8))
sed -n "$trusted_checkout_line,$trusted_checkout_end"p "$workflow" | grep -Fq 'submodules: recursive'
grep -Fq 'BOOT_THRESHOLD" -le 4' "$workflow"
if grep -Fq 'SIGNING_MESSAGE=' "$workflow"; then
  echo "Signing messages must not be transported through GITHUB_ENV" >&2
  exit 1
fi
prepare_line="$(grep -nF 'build-production-firmware.sh" --prepare' "$workflow" | head -1 | cut -d: -f1)"
ancestry_line="$(grep -nF 'name: Refuse unreviewed refs' "$workflow" | cut -d: -f1)"
metadata_line="$(grep -nF 'name: Record exact build inputs' "$workflow" | cut -d: -f1)"
[[ -n "$ancestry_line" && -n "$prepare_line" && -n "$metadata_line" && "$ancestry_line" -lt "$prepare_line" && "$prepare_line" -lt "$metadata_line" ]]
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/bin"
cat > "$root/bin/docker" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  build) exit 0 ;;
  run)
    [[ " $* " == *" --network none "* ]]
    if [[ " $* " == *" upgrade-generator.py dump "* || " $* " == *"/upgrade-generator.py dump "* ]]; then
      printf 'SECTION "main"\n  version: 1.2.3\n'
      exit 0
    fi
    [[ " $* " == *" ./build_firmware.sh main bootloader assemble ownership "* ]]
    case "${BUILD_CASE:-ok}" in
      fail) exit 1 ;;
      missing) exit 0 ;;
    esac
    mkdir -p release
    printf 'initial' > release/initial_firmware.bin
    printf 'upgrade' > release/specter_upgrade.bin
    cp release/specter_upgrade.bin release/specter_upgrade_unsigned.bin
    case "${BUILD_CASE:-ok}" in
      mismatch) echo different > release/specter_upgrade_unsigned.bin ;;
      empty) : > release/initial_firmware.bin ;;
      symlink) rm release/initial_firmware.bin; ln -s specter_upgrade.bin release/initial_firmware.bin ;;
      unexpected-output) printf 'unexpected\n' > release/unexpected.bin ;;
      release-symlink) rm -rf release; ln -s missing-release release ;;
      mutate-key) printf 'changed key\n' > bootloader/keys/production/pubkeys.c ;;
      mutate-source) printf 'changed build input\n' > build_firmware.sh ;;
      mutate-untracked) printf 'new injected input\n' > extra-build-input.txt ;;
      mutate-submodule) printf 'changed submodule input\n' > bootloader/test-submodule/input.txt ;;
      mutate-submodule-untracked) printf 'new submodule input\n' > bootloader/test-submodule/extra-input.txt ;;
      mutate-metadata)
        printf 'replacement key metadata\n' > release/meta/production-keys.txt
        ;;
      mutate-source-commit)
        printf '0000000000000000000000000000000000000000\n' > release/meta/source-commit.txt
        ;;
      mutate-submodules)
        printf 'unrecorded submodule state\n' > release/meta/submodules.txt
        ;;
      build-log-symlink)
        rm -f build.log
        ln -s bootloader/keys/production/pubkeys.c build.log
        ;;
    esac
    printf 'mock build output\n'
    ;;
  *) exit 2 ;;
esac
MOCK
chmod +x "$root/bin/docker"
export PATH="$root/bin:$PATH"
fixture() {
  mkdir -p "$root/$1/bootloader/keys/"{production,selfsigned}
  cd "$root/$1"
  git init -q
  printf '/release/\n' > .gitignore
  echo 'public key fixture' > bootloader/keys/production/pubkeys.c
  echo 'selfsigned key fixture' > bootloader/keys/selfsigned/pubkeys.c
  echo 'build input fixture' > build_firmware.sh
  git add .gitignore bootloader/keys/production/pubkeys.c bootloader/keys/selfsigned/pubkeys.c build_firmware.sh
  git -c user.name=Test -c user.email=test@example.invalid commit -qm fixture
}
prepare_metadata() {
  bash "$script" --prepare
  git rev-parse HEAD > release/meta/source-commit.txt
  git submodule status --recursive > release/meta/submodules.txt
  sha256sum bootloader/keys/production/pubkeys.c > release/meta/production-pubkeys.sha256
  printf 'fixture keys\n' > release/meta/production-keys.txt
}
reject() {
  if bash "$script"; then echo "Unexpected success: $PWD" >&2; exit 1; fi
}
reject_prepare() {
  if bash "$script" --prepare; then echo "Unexpected prepare success: $PWD" >&2; exit 1; fi
}
fixture preexisting_release
mkdir -p release/meta
touch release/meta/stale.txt
reject_prepare
fixture preexisting_release_symlink
ln -s missing-target release
reject_prepare
fixture preexisting_log
touch build.log
reject_prepare
fixture success
prepare_metadata
bash "$script"
test -s build.log
grep -Fq 'mock build output' build.log
cmp bootloader/keys/{production,selfsigned}/pubkeys.c
(cd release && sha256sum --check sha256.presign.txt)
test ! -e release/sha256.txt
reject
for case_name in fail missing mismatch empty symlink unexpected-output release-symlink mutate-key mutate-source mutate-untracked mutate-metadata mutate-source-commit mutate-submodules build-log-symlink; do
  fixture "$case_name"
  prepare_metadata
  BUILD_CASE="$case_name" reject
  test ! -e release/sha256.presign.txt
done
fixture mutate_submodule_tree
mkdir -p "$root/submodule-source"
cd "$root/submodule-source"
git init -q
echo 'submodule input fixture' > input.txt
git add input.txt
git -c user.name=Test -c user.email=test@example.invalid commit -qm fixture
cd "$root/mutate_submodule_tree"
git -c protocol.file.allow=always submodule add --quiet "$root/submodule-source" bootloader/test-submodule
git add .gitmodules bootloader/test-submodule
git -c user.name=Test -c user.email=test@example.invalid commit -qm 'add tracked submodule fixture'
prepare_metadata
BUILD_CASE=mutate-submodule reject
test ! -e release/sha256.presign.txt
fixture mutate_submodule_untracked_tree
mkdir -p "$root/submodule-untracked-source"
cd "$root/submodule-untracked-source"
git init -q
echo 'submodule input fixture' > input.txt
git add input.txt
git -c user.name=Test -c user.email=test@example.invalid commit -qm fixture
cd "$root/mutate_submodule_untracked_tree"
git -c protocol.file.allow=always submodule add --quiet "$root/submodule-untracked-source" bootloader/test-submodule
git add .gitmodules bootloader/test-submodule
git -c user.name=Test -c user.email=test@example.invalid commit -qm 'add tracked submodule fixture'
prepare_metadata
BUILD_CASE=mutate-submodule-untracked reject
test ! -e release/sha256.presign.txt
fixture stale_log
prepare_metadata
touch build.log
reject
fixture stale_manifest
prepare_metadata
touch release/sha256.txt
reject
fixture stale_metadata
prepare_metadata
touch release/meta/unexpected.txt
reject
fixture metadata_symlink
prepare_metadata
ln -s ../specter_upgrade.bin release/meta/signing-message.txt
reject
# Execute the workflow summary against a repository fixture to test the
# generated dispatch command without calling the GitHub API.
summary_script="$root/summary.sh"
awk '
  /name: Create reproducible build summary/ { in_step=1; next }
  in_step && /name: Upload reproducible build artifacts/ { exit }
  in_step && /run: \|/ { in_script=1; next }
  in_script { sub(/^          /, ""); print }
' "$workflow" > "$summary_script"
fixture release_summary
prepare_metadata
bash "$script"
printf 'test message\n' > release/meta/signing-message.txt
export GITHUB_REPOSITORY=example/test-fork BOOT_THRESHOLD=3 MAIN_THRESHOLD=3
export GITHUB_STEP_SUMMARY="$root/summary.txt" BUILD_REF=""
bash "$summary_script"
grep -Fq 'Not ready for finalization' "$GITHUB_STEP_SUMMARY"
! grep -Fq 'gh api repos/' "$GITHUB_STEP_SUMMARY"
git tag v1.2.3
: > "$GITHUB_STEP_SUMMARY"
bash "$summary_script"
grep -Fq 'gh api repos/example/test-fork/dispatches' "$GITHUB_STEP_SUMMARY"
grep -Fq 'client_payload[signature_3]' "$GITHUB_STEP_SUMMARY"
! grep -Fq 'client_payload[signature_4]' "$GITHUB_STEP_SUMMARY"
: > "$GITHUB_STEP_SUMMARY"
if BUILD_REF=v1.2.4 bash "$summary_script"; then
  echo "Unexpected finalization for mismatched tag" >&2
  exit 1
fi
git -c user.name=Test -c user.email=test@example.invalid commit --allow-empty -qm 'different commit'
: > "$GITHUB_STEP_SUMMARY"
bash "$summary_script"
grep -Fq 'Not ready for finalization' "$GITHUB_STEP_SUMMARY"
! grep -Fq 'gh api repos/' "$GITHUB_STEP_SUMMARY"
echo 'Shared unsigned production build contract passed'
