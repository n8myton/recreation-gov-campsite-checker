#!/bin/bash
# Package Lambda functions for deployment
# Usage: ./scripts/package.sh [campbot|telegram|all]

set -e  # Exit on error

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOYMENT_DIR="$PROJECT_ROOT/deployment"
TEMP_DIR="/tmp/campbot_build"

# Colors for output
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${BLUE}🏕️  CampBot Package Builder${NC}\n"

# Function to package Telegram Bot
package_telegram() (
    echo -e "${YELLOW}📦 Packaging Telegram Bot...${NC}"

    local telegram_dir="$PROJECT_ROOT/src/telegram_bot"
    local campbot_dir="$PROJECT_ROOT/src/campsite_checker"
    local build_dir
    build_dir=$(mktemp -d)
    trap 'rm -rf "$build_dir"' EXIT
    python3 -m pip install -q -r "$telegram_dir/telegram_requirements.txt" -t "$build_dir"
    cp "$telegram_dir"/{telegram_handler.py,access_control.py,mini_app.py,mini_app.html,sierra_permits.py} "$build_dir/"
    cp "$campbot_dir"/{recgov.py,notification_history.py,permit_reminders.py} "$build_dir/"
    cp -r "$campbot_dir"/{clients,enums,utils} "$build_dir/"

    # Remove old package
    rm -f "$DEPLOYMENT_DIR/telegram_bot.zip"

    cd "$build_dir"
    zip -q -r "$DEPLOYMENT_DIR/telegram_bot.zip" . -x "*.pyc" "*__pycache__*" "*.dist-info/*"
    
    # Check size
    SIZE=$(du -h "$DEPLOYMENT_DIR/telegram_bot.zip" | cut -f1)
    echo -e "${GREEN}✅ Telegram bot packaged: ${SIZE}${NC}"
    echo ""
)

# Function to package Campsite Checker
package_campbot() {
    echo -e "${YELLOW}📦 Packaging Campsite Checker...${NC}"
    
    # Clean up old temp directory
    rm -rf "$TEMP_DIR"
    mkdir -p "$TEMP_DIR"
    
    # Install dependencies
    echo "   Installing dependencies..."
    pip3 install -q -r "$PROJECT_ROOT/src/campsite_checker/campsite_requirements.txt" \
        -t "$TEMP_DIR" --upgrade 2>&1 | grep -v "Requirement already satisfied" || true
    
    # Copy source files
    echo "   Copying source files..."
    cp "$PROJECT_ROOT/src/campsite_checker/campsite_handler.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/campsite_checker/camping.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/campsite_checker/permits.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/campsite_checker/permit_reminders.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/telegram_bot/sierra_permits.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/campsite_checker/recgov.py" "$TEMP_DIR/"
    cp "$PROJECT_ROOT/src/campsite_checker/notification_history.py" "$TEMP_DIR/"
    cp -r "$PROJECT_ROOT/src/campsite_checker/clients" "$TEMP_DIR/"
    cp -r "$PROJECT_ROOT/src/campsite_checker/enums" "$TEMP_DIR/"
    cp -r "$PROJECT_ROOT/src/campsite_checker/utils" "$TEMP_DIR/"
    
    # Remove old package
    rm -f "$DEPLOYMENT_DIR/campsite_checker.zip"
    
    # Create new package
    echo "   Creating zip archive..."
    cd "$TEMP_DIR"
    zip -q -r "$DEPLOYMENT_DIR/campsite_checker.zip" . \
        -x "*.pyc" \
        -x "*__pycache__*" \
        -x "*.dist-info/*" \
        -x "*/tests/*" \
        -x "*/test/*"
    
    # Check size
    SIZE=$(du -h "$DEPLOYMENT_DIR/campsite_checker.zip" | cut -f1)
    echo -e "${GREEN}✅ Campsite checker packaged: ${SIZE}${NC}"
    echo -e "   Expected size: 1.5-2.5 MB"
    echo ""
    
    # Clean up
    rm -rf "$TEMP_DIR"
}

# Main logic
case "${1:-all}" in
    telegram)
        package_telegram
        ;;
    campbot)
        package_campbot
        ;;
    all)
        package_telegram
        package_campbot
        ;;
    *)
        echo "Usage: $0 [campbot|telegram|all]"
        exit 1
        ;;
esac

echo -e "${GREEN}🎉 Packaging complete!${NC}"
echo -e "Packages are in: ${BLUE}$DEPLOYMENT_DIR${NC}"
echo ""
echo "Next steps:"
echo "  1. Deploy: ./scripts/deploy.sh [campbot|telegram|all]"
echo "  2. Or manually: aws lambda update-function-code --function-name campbot --zip-file fileb://deployment/campsite_checker.zip"
