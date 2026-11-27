#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENDOR_DIR="$ROOT_DIR/vendor"
WDA_DIR="$VENDOR_DIR/WebDriverAgent"

mkdir -p "$VENDOR_DIR"

if [ ! -d "$WDA_DIR/.git" ]; then
  echo ">>> Cloning Appium WebDriverAgent into $WDA_DIR ..."
  git clone --depth 1 https://github.com/appium/WebDriverAgent.git "$WDA_DIR"
else
  echo ">>> WebDriverAgent already exists at $WDA_DIR"
fi

echo ">>> Checking Xcode Developer Directory ..."
export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
if [ ! -d "$DEVELOPER_DIR" ]; then
  echo "ERROR: /Applications/Xcode.app not found. Please install Xcode from the App Store."
  exit 1
fi

xcodebuild -version

echo ""
echo ">>> Signing identities currently in Keychain:"
security find-identity -v -p codesigning || true

echo ""
echo ">>> Next one-time setup on your Mac & iOS 18 iPhone:"
echo "1. Open Xcode -> Settings -> Accounts -> Sign in with your Apple ID (free or paid)."
echo "2. Open $WDA_DIR/WebDriverAgent.xcodeproj in Xcode:"
echo "   open \"$WDA_DIR/WebDriverAgent.xcodeproj\""
echo "3. Select Target [WebDriverAgentRunner] -> Signing & Capabilities -> Team: choose your Apple ID,"
echo "   and change Bundle Identifier (e.g. com.yourname.WebDriverAgentRunner)."
echo "4. Connect iPhone 18 via USB, trust this computer, enable Developer Mode (设置 -> 隐私与安全性 -> 开发者模式),"
echo "   and enable Settings -> Developer -> Enable UI Automation."
echo "5. In Xcode, select your iPhone as Run destination and press Cmd+U (Product -> Test) once to install WDA."
echo "   On iPhone: Settings -> General -> VPN & Device Management -> Trust your Apple ID developer certificate."
echo "6. After that one-time install, close Xcode and use this controller app — it will auto-launch WDA over USB!"
