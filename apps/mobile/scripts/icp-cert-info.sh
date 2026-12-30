#!/usr/bin/env bash
# Extract iOS App ICP filing (工信部 App 备案) certificate fields:
# Bundle ID, Team ID, Certificate Subject/Expiry, Public Key (PEM & single-line),
# MD5 fingerprint, SHA-1 fingerprint, and SHA-256 fingerprint.
#
# Usage:
#   apps/mobile/scripts/icp-cert-info.sh                      # inspect Apple Distribution cert in login keychain
#   apps/mobile/scripts/icp-cert-info.sh path/to/dist.cer     # inspect downloaded Apple Distribution .cer/.pem
#   apps/mobile/scripts/icp-cert-info.sh path/to/App.ipa      # inspect signing cert embedded in an exported .ipa
#   apps/mobile/scripts/icp-cert-info.sh path/to/App.app      # inspect signing cert of a signed .app bundle
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
pbxproj="$here/ios/OpenProgram.xcodeproj/project.pbxproj"

bundle_id="$(grep -m1 'PRODUCT_BUNDLE_IDENTIFIER =' "$pbxproj" | sed -E 's/.*= *([^;]+);/\1/' | tr -d '[:space:]')"
team_id="$(grep -m1 'DEVELOPMENT_TEAM =' "$pbxproj" | sed -E 's/.*= *([^;]+);/\1/' | tr -d '[:space:]')"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

cert_pem="$tmp/cert.pem"
source_desc=""

if [[ $# -ge 1 ]]; then
  input="$1"
  if [[ ! -e "$input" ]]; then
    echo "error: path not found: $input" >&2
    exit 1
  fi
  case "$input" in
    *.ipa)
      unzip -q "$input" 'Payload/*.app/*' -d "$tmp/ipa"
      app_bundle="$(find "$tmp/ipa/Payload" -maxdepth 1 -name '*.app' | head -n 1)"
      if [[ -z "$app_bundle" ]]; then
        echo "error: no .app bundle found inside $input" >&2
        exit 1
      fi
      (cd "$tmp" && codesign -d --extract-certificates "$app_bundle" >/dev/null 2>&1)
      if [[ ! -s "$tmp/codesign0" ]]; then
        echo "error: could not extract signing certificate from $app_bundle" >&2
        exit 1
      fi
      openssl x509 -inform DER -in "$tmp/codesign0" -out "$cert_pem"
      source_desc="IPA signing certificate ($input)"
      ;;
    *.app)
      (cd "$tmp" && codesign -d --extract-certificates "$input" >/dev/null 2>&1)
      if [[ ! -s "$tmp/codesign0" ]]; then
        echo "error: could not extract signing certificate from $input" >&2
        exit 1
      fi
      openssl x509 -inform DER -in "$tmp/codesign0" -out "$cert_pem"
      source_desc=".app signing certificate ($input)"
      ;;
    *)
      if openssl x509 -inform PEM -in "$input" -out "$cert_pem" >/dev/null 2>&1; then
        source_desc="PEM certificate ($input)"
      elif openssl x509 -inform DER -in "$input" -out "$cert_pem" >/dev/null 2>&1; then
        source_desc="DER certificate ($input)"
      else
        echo "error: unsupported certificate format: $input (expected .cer, .pem, .ipa, or .app)" >&2
        exit 1
      fi
      ;;
  esac
else
  # Look for Apple Distribution or iPhone Distribution certificate in macOS Keychain.
  for prefix in "Apple Distribution:" "iPhone Distribution:"; do
    if security find-certificate -c "$prefix" -p >"$cert_pem" 2>/dev/null && [[ -s "$cert_pem" ]]; then
      source_desc="macOS Keychain ($prefix)"
      break
    fi
  done
  if [[ ! -s "$cert_pem" ]]; then
    echo "error: no Apple Distribution / iPhone Distribution certificate found in macOS Keychain." >&2
    echo "hint: run 'bash apps/mobile/scripts/testflight.sh --export-only' first, or download" >&2
    echo "      your Apple Distribution .cer from Apple Developer Portal and pass its path:" >&2
    echo "      bash apps/mobile/scripts/icp-cert-info.sh /path/to/distribution.cer" >&2
    exit 1
  fi
fi

subject="$(openssl x509 -in "$cert_pem" -noout -subject | sed 's/^subject=//')"
issuer="$(openssl x509 -in "$cert_pem" -noout -issuer | sed 's/^issuer=//')"
serial="$(openssl x509 -in "$cert_pem" -noout -serial | sed 's/^serial=//')"
not_before="$(openssl x509 -in "$cert_pem" -noout -startdate | sed 's/^notBefore=//')"
not_after="$(openssl x509 -in "$cert_pem" -noout -enddate | sed 's/^notAfter=//')"

md5_colon="$(openssl x509 -in "$cert_pem" -noout -fingerprint -md5 | sed 's/.*=//')"
md5_plain="$(echo "$md5_colon" | tr -d ':' | tr '[:lower:]' '[:upper:]')"
md5_lower="$(echo "$md5_plain" | tr '[:upper:]' '[:lower:]')"

sha1_colon="$(openssl x509 -in "$cert_pem" -noout -fingerprint -sha1 | sed 's/.*=//')"
sha1_plain="$(echo "$sha1_colon" | tr -d ':' | tr '[:lower:]' '[:upper:]')"
sha1_lower="$(echo "$sha1_plain" | tr '[:upper:]' '[:lower:]')"

sha256_colon="$(openssl x509 -in "$cert_pem" -noout -fingerprint -sha256 | sed 's/.*=//')"
sha256_plain="$(echo "$sha256_colon" | tr -d ':' | tr '[:lower:]' '[:upper:]')"

pubkey_pem="$(openssl x509 -in "$cert_pem" -pubkey -noout)"
# Single-line Base64 public key (no BEGIN/END headers, no whitespace) — used by MIIT/cloud ICP forms.
pubkey_b64="$(echo "$pubkey_pem" | grep -v '^-----' | tr -d '[:space:]')"
# Raw RSA modulus hex (without colons/spaces), shown in macOS Keychain Access "Public Key" field.
pubkey_modulus="$(openssl x509 -in "$cert_pem" -noout -modulus | sed 's/^Modulus=//')"

cat <<EOF
=== OpenProgram iOS App ICP Filing Info (工信部 iOS App 备案技术特征) ===
Source       : $source_desc
App Name     : OpenProgram
Bundle ID    : $bundle_id
Team ID      : $team_id

--- Certificate Metadata ---
Subject      : $subject
Issuer       : $issuer
Serial       : $serial
Valid From   : $not_before
Valid Until  : $not_after

--- Fingerprints (证书指纹 / 签名) ---
MD5 (UPPER)  : $md5_plain
MD5 (lower)  : $md5_lower
MD5 (colon)  : $md5_colon
SHA-1 (UPPER): $sha1_plain
SHA-1 (lower): $sha1_lower
SHA-1 (colon): $sha1_colon
SHA-256      : $sha256_plain

--- Public Key (SPKI Base64, single-line, no headers/spaces) ---
$pubkey_b64

--- Public Key (PEM) ---
$pubkey_pem

--- RSA Public Key Modulus (Hex, matches macOS Keychain Access view) ---
$pubkey_modulus
EOF
