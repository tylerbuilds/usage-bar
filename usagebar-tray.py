#!/usr/bin/python3
"""
UsageBar: A premium AI usage tracker for Linux system trays.
Inspired by CodexBar.app (macOS).

This script provides a GTK3-based system tray icon with an expandable menu
to monitor usage limits across various AI providers.
"""

# Add script directory to path for local module imports
import sys
import os
_script_dir = os.path.dirname(os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

import gi

# Ensure we have the correct GTK and AppIndicator versions
try:
    gi.require_version('Gtk', '3.0')
    gi.require_version('AppIndicator3', '0.1')
    gi.require_version('Gdk', '3.0')
except ValueError as e:
    print(f"Error: Missing system dependencies. {e}")
    print("Please install libappindicator3-1 and python3-gi.")
    sys.exit(1)

from gi.repository import Gtk, AppIndicator3, GLib, Gdk, GdkPixbuf
import subprocess
import signal
import json
import webbrowser
from datetime import datetime
import threading
import importlib.util
import math
from concurrent.futures import ThreadPoolExecutor, as_completed

# Import history tracking using importlib (more reliable than regular imports)
try:
    spec = importlib.util.spec_from_file_location("usagebar_history", os.path.join(_script_dir, "usagebar-history.py"))
    usagebar_history = importlib.util.module_from_spec(spec)
    sys.modules["usagebar_history"] = usagebar_history
    spec.loader.exec_module(usagebar_history)
    UsageHistory = usagebar_history.UsageHistory
    HISTORY_AVAILABLE = True
    print("[UsageBar] ✓ History tracking module loaded")
except Exception as e:
    HISTORY_AVAILABLE = False
    UsageHistory = None
    print(f"[UsageBar] ✗ History tracking not available: {e}")

# Import chart rendering using importlib
try:
    spec = importlib.util.spec_from_file_location("usagebar_charts", os.path.join(_script_dir, "usagebar-charts.py"))
    usagebar_charts = importlib.util.module_from_spec(spec)
    sys.modules["usagebar_charts"] = usagebar_charts
    spec.loader.exec_module(usagebar_charts)
    UsageChart = usagebar_charts.UsageChart
    CHARTS_AVAILABLE = True
    print("[UsageBar] ✓ Chart rendering module loaded")
except Exception as e:
    CHARTS_AVAILABLE = False
    UsageChart = None
    print(f"[UsageBar] ✗ Chart rendering not available: {e}")

# --- Configuration & Constants ---

# Application directory for settings
CONFIG_DIR = os.path.expanduser("~/.config/usagebar")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")

# Assets directory (icons, CSS, etc.)
ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
ICONS_DIR = os.path.join(ASSETS_DIR, "icons")
CSS_FILE = os.path.join(ASSETS_DIR, "style.css")

# Provider display configuration
# Icons and Dashboard URLs
PROVIDER_CONFIG = {
    'codex': {'icon': '🤖', 'name': 'Codex', 'url': 'https://platform.openai.com/usage'},
    'claude': {'icon': '🧠', 'name': 'Claude', 'url': 'https://claude.ai'},
    'cursor': {'icon': '⚡', 'name': 'Cursor', 'url': 'https://cursor.com'},
    'gemini': {'icon': '💎', 'name': 'Gemini', 'url': 'https://aistudio.google.com'},
    'zai': {'icon': '⚡', 'name': 'Z.ai', 'url': 'https://z.ai'},
    'antigravity': {'icon': '🚀', 'name': 'Antigravity', 'url': 'https://antigravity.dev'},
    'factory': {'icon': '🏭', 'name': 'Factory', 'url': 'https://app.factory.ai'}
}

# providers that are considered "critical" for the tray icon label
PRIMARY_PROVIDERS = ['codex', 'claude', 'gemini', 'zai']
INDICATOR_LABEL_GUIDE = "🔴 100%"
PROVIDER_CLI_TIMEOUT_SECONDS = 8
PROVIDER_REFRESH_WORKERS = 4
STALE_PROVIDER_TTL_SECONDS = 3600
PROVIDER_QUIET_ERRORS = {'cursor', 'factory', 'antigravity', 'zai'}

class UsageBarTray:
    """The main application class for the UsageBar system tray."""

    def __init__(self):
        print("[UsageBar] Initializing system tray application...")

        # Load custom CSS styling
        self.load_css()

        # Initialize the AppIndicator
        # Try to use custom icon, fallback to system icon
        icon_path = os.path.join(ICONS_DIR, "usagebar-icon.svg")
        if os.path.exists(icon_path):
            icon_name = icon_path
        else:
            icon_name = "utilities-system-monitor"
            print(f"[UsageBar] Warning: Custom icon not found, using system icon")

        self.indicator = AppIndicator3.Indicator.new(
            "usagebar-tray",
            icon_name,
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.set_indicator_label("⏳")

        self.provider_data = []
        self.last_refresh = None
        self.is_refreshing = False
        self.partial_error_message = None
        self.last_successful_providers = set()
        self.provider_cache = {}

        # Initialize history tracking
        if HISTORY_AVAILABLE:
            try:
                self.history = UsageHistory()
                print("[UsageBar] History tracking enabled")
            except Exception as e:
                print(f"[UsageBar] Warning: Could not initialize history: {e}")
                self.history = None
        else:
            self.history = None

        # Load user settings or set defaults
        self.load_settings()
        self.load_provider_cache_from_history()

        # Set the initial menu state
        self.set_loading_menu()

        # Trigger the first data fetch
        GLib.timeout_add(500, self.trigger_refresh)

        # Schedule periodic background refreshes
        GLib.timeout_add_seconds(self.refresh_interval, self.trigger_refresh_loop)

        print("[UsageBar] Initialization complete.")

    def load_settings(self):
        """Load settings from the local config file."""
        self.refresh_interval = 300 # Default: 5 minutes
        self.show_details = False
        self.sparkline_width = 14  # shorter width is less likely to clip on GNOME
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, 'r') as f:
                    s = json.load(f)
                    self.refresh_interval = s.get('refresh_interval', 300)
                    self.show_details = s.get('show_details', False)
        except Exception as e:
            print(f"[UsageBar] Warning: Failed to load settings: {e}")

    def load_css(self):
        """Apply custom CSS styling to the application with theme detection."""
        if not os.path.exists(CSS_FILE):
            print(f"[UsageBar] CSS file not found at {CSS_FILE}, using default styling")
            return

        try:
            style_provider = Gtk.CssProvider()

            # Load CSS from file
            style_provider.load_from_path(CSS_FILE)

            # Detect if system is in dark mode
            settings = Gtk.Settings.get_default()
            is_dark = settings.get_property("gtk-application-prefer-dark-theme")

            # Apply to default screen
            screen = Gdk.Screen.get_default()
            if screen:
                Gtk.StyleContext.add_provider_for_screen(
                    screen,
                    style_provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

                theme_name = "dark" if is_dark else "light"
                print(f"[UsageBar] Custom CSS loaded from {CSS_FILE} ({theme_name} theme)")
        except Exception as e:
            print(f"[UsageBar] Warning: Failed to load CSS: {e}")

    def detect_system_theme(self):
        """Detect if system is using dark theme."""
        try:
            settings = Gtk.Settings.get_default()
            return settings.get_property("gtk-application-prefer-dark-theme")
        except:
            return False  # Default to light theme

    def save_settings(self):
        """Save current settings to the local config file."""
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            with open(SETTINGS_FILE, 'w') as f:
                json.dump({
                    'refresh_interval': self.refresh_interval,
                    'show_details': self.show_details
                }, f)
        except Exception as e:
            print(f"[UsageBar] Error: Failed to save settings: {e}")

    def trigger_refresh_loop(self):
        """Callback for periodic status updates."""
        self.trigger_refresh()
        return True # Keep the timer running

    def trigger_refresh(self):
        """Asynchronously trigger a refresh of usage data."""
        if self.is_refreshing:
            return False
            
        self.is_refreshing = True
        # Set loading icon in tray
        if not self.last_refresh:
            self.set_indicator_label("⏳")
        
        # Run the CLI in a separate thread to keep UI responsive
        thread = threading.Thread(target=self.fetch_all_data_thread, daemon=True)
        thread.start()
        return False

    def fetch_all_data_thread(self):
        """Background thread logic for calling the Swift CLI."""
        try:
            data, errors = self.fetch_all_providers_data()

            if data:
                partial_error = self.summarize_errors(errors)
                GLib.idle_add(self.on_data_ready, data, partial_error)
            else:
                message = self.summarize_errors(errors) or "No provider data returned"
                GLib.idle_add(self.on_error, message)
        except Exception as e:
            print(f"[UsageBar] Data fetch error: {e}")
            GLib.idle_add(self.on_error, str(e))
        finally:
            GLib.idle_add(self.on_refresh_complete)

    def on_refresh_complete(self):
        """Main thread callback to clear active refresh state."""
        self.is_refreshing = False
        return False

    def on_data_ready(self, data, partial_error=None):
        """Main thread callback for successful data fetch."""
        now = datetime.now()
        self.update_provider_cache(data, now)
        self.prune_provider_cache(now)
        self.provider_data = self.cached_provider_payloads()
        if data:
            self.last_refresh = now
            self.last_successful_providers.update(
                str(item.get('provider', '')).lower()
                for item in data
                if isinstance(item, dict) and item.get('provider'))
        self.partial_error_message = partial_error

        # Save to history
        if self.history and data:
            try:
                self.history.save_snapshot(data)
            except Exception as e:
                print(f"[UsageBar] Warning: Failed to save history: {e}")

        self.build_full_menu()
        return False

    def on_error(self, msg):
        """Main thread callback for data fetch failures."""
        now = datetime.now()
        self.prune_provider_cache(now)
        cached = self.cached_provider_payloads()
        if cached:
            self.provider_data = cached
            self.partial_error_message = msg
            self.build_full_menu()
            return False

        self.partial_error_message = None
        self.build_error_menu(msg)
        return False

    def set_loading_menu(self):
        """Build the initial 'Loading' menu."""
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label="⏳ Loading providers...")
        item.set_sensitive(False)
        menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        
        refresh = Gtk.MenuItem(label="🔄 Refresh Now")
        refresh.connect("activate", lambda w: self.trigger_refresh())
        menu.append(refresh)
        
        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="❌ Quit UsageBar")
        quit_item.connect("activate", lambda w: Gtk.main_quit())
        menu.append(quit_item)
        
        menu.show_all()
        self.indicator.set_menu(menu)

    def load_provider_cache_from_history(self):
        """Warm provider cache from historical snapshots so rows stay visible after restart."""
        if not self.history:
            return

        try:
            latest = self.history.get_latest_snapshots()
        except Exception as e:
            print(f"[UsageBar] Warning: Could not load history cache: {e}")
            return

        now = datetime.now()
        restored = 0
        for provider_id, snapshot in latest.items():
            if not isinstance(snapshot, dict):
                continue
            payload = snapshot.get("data")
            if not isinstance(payload, dict):
                continue
            usage = payload.get("usage")
            if not isinstance(usage, dict) or not usage:
                continue

            provider_key = str(provider_id).lower()
            self.provider_cache[provider_key] = {
                "data": payload,
                "seen_at": now,
            }
            self.last_successful_providers.add(provider_key)
            restored += 1

        if restored > 0:
            self.provider_data = self.cached_provider_payloads()
            print(f"[UsageBar] Restored {restored} provider rows from history cache")

    def provider_timeout_seconds(self, provider_id):
        """Provider-specific CLI timeout tuning."""
        if provider_id == "claude":
            return 15
        if provider_id in {"cursor", "factory", "antigravity"}:
            return 5
        return PROVIDER_CLI_TIMEOUT_SECONDS

    def fetch_single_provider_data(self, provider_id):
        """
        Fetch one provider using the CLI with an isolated timeout.

        Returns:
            Tuple[dict|None, str|None] -> (provider_payload, error_message)
        """
        cmd = ["usagebar", "usage", "--provider", provider_id, "--format", "json"]
        timeout_seconds = self.provider_timeout_seconds(provider_id)
        proc = None
        try:
            # start_new_session=True puts the child in its own process group so
            # we can killpg the whole subtree on timeout — otherwise grandchildren
            # (node, codex) get reparented to systemd and live forever.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            return None, f"{provider_id}: timed out after {timeout_seconds}s"
        except Exception as e:
            if proc is not None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass
            return None, f"{provider_id}: {e}"

        payload = self.parse_provider_payload(stdout)
        stderr_summary = self.summarize_stderr(stderr, max_lines=1)

        if isinstance(payload, list) and payload:
            first = payload[0]
            if not isinstance(first, dict):
                return None, f"{provider_id}: invalid payload shape"
            if returncode != 0 and stderr_summary:
                return first, f"{provider_id}: {stderr_summary}"
            return first, None

        if stderr_summary:
            return None, f"{provider_id}: {stderr_summary}"
        if returncode != 0:
            return None, f"{provider_id}: exit {returncode}"
        return None, f"{provider_id}: no data"

    def fetch_all_providers_data(self):
        """Fetch all providers in parallel so one stuck provider does not block the tray."""
        provider_ids = list(PROVIDER_CONFIG.keys())
        results = []
        errors = []

        max_workers = min(PROVIDER_REFRESH_WORKERS, len(provider_ids))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(self.fetch_single_provider_data, provider_id): provider_id
                for provider_id in provider_ids
            }
            for future in as_completed(futures):
                provider_id = futures[future]
                try:
                    provider_payload, error = future.result()
                except Exception as e:
                    errors.append(f"{provider_id}: {e}")
                    continue

                if provider_payload is not None:
                    results.append(provider_payload)
                if error:
                    errors.append(error)

        return results, errors

    def update_provider_cache(self, provider_data, seen_at):
        """Merge latest provider payloads into in-memory cache."""
        for item in provider_data:
            if not isinstance(item, dict):
                continue
            provider_id = str(item.get("provider", "")).lower()
            if not provider_id:
                continue
            self.provider_cache[provider_id] = {
                "data": item,
                "seen_at": seen_at,
            }

    def prune_provider_cache(self, now):
        """Drop stale provider cache entries that have not refreshed recently."""
        stale_ids = []
        for provider_id, entry in self.provider_cache.items():
            seen_at = entry.get("seen_at")
            if not isinstance(seen_at, datetime):
                stale_ids.append(provider_id)
                continue
            age_seconds = (now - seen_at).total_seconds()
            if age_seconds > STALE_PROVIDER_TTL_SECONDS:
                stale_ids.append(provider_id)

        for provider_id in stale_ids:
            self.provider_cache.pop(provider_id, None)

    def cached_provider_payloads(self):
        """Return current cached provider payloads as a list."""
        return [entry.get("data", {}) for entry in self.provider_cache.values() if isinstance(entry, dict)]

    def summarize_errors(self, errors, show=3):
        """Summarize a list of provider errors into a compact single-line message."""
        if not errors:
            return None

        surfaced = []
        hidden_provider_ids = []
        for raw in errors:
            provider_id, message = self.split_provider_error(raw)
            if self.should_hide_partial_error(provider_id, message):
                if provider_id:
                    hidden_provider_ids.append(provider_id)
                continue
            surfaced.append((provider_id, message))

        if not surfaced:
            return None

        provider_names = []
        message_fallback = []
        for provider_id, message in surfaced:
            if provider_id:
                provider_names.append(self.provider_display_name(provider_id))
            elif message:
                message_fallback.append(message)

        provider_names = sorted(set(provider_names))
        hidden_provider_ids = sorted(set(hidden_provider_ids))

        if provider_names:
            base = f"Unavailable: {', '.join(provider_names[:show])}"
            extra = len(provider_names) - show
            if extra > 0:
                base += f" +{extra} more"
            return base[:220]

        shown = message_fallback[:show]
        if len(message_fallback) > show:
            shown.append(f"+{len(message_fallback) - show} more")
        return " | ".join(shown)[:220]

    def split_provider_error(self, raw_error):
        """Split a serialized provider error into (provider_id, message)."""
        text = (raw_error or "").strip()
        if not text:
            return None, ""
        if ":" not in text:
            return None, text
        provider_id, message = text.split(":", 1)
        provider_id = provider_id.strip().lower()
        message = message.strip()
        if provider_id not in PROVIDER_CONFIG:
            return None, text
        return provider_id, message

    def provider_display_name(self, provider_id):
        """Human display name for provider id."""
        return PROVIDER_CONFIG.get(provider_id, {}).get("name", provider_id)

    def should_hide_partial_error(self, provider_id, message):
        """
        Hide expected "not configured/not logged in" errors from the top banner.

        We still surface these errors after a provider has successfully loaded once.
        """
        if not provider_id:
            return False
        if provider_id not in PROVIDER_QUIET_ERRORS:
            return False

        lower_message = (message or "").lower()
        expected_patterns = [
            "no cursor session found",
            "no factory session found",
            "language server not detected",
            "failed to parse z.ai response",
            "z.ai json decoding error",
        ]

        if provider_id in self.last_successful_providers:
            return False

        return any(pattern in lower_message for pattern in expected_patterns)

    def parse_provider_payload(self, raw_stdout):
        """
        Parse provider JSON payload from CLI stdout.

        Handles plain JSON arrays, pretty-printed arrays, and prefixed text.
        """
        text = (raw_stdout or "").strip()
        if not text:
            return None

        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass

        decoder = json.JSONDecoder()
        for idx, char in enumerate(text):
            if char != "[":
                continue
            try:
                parsed, _ = decoder.raw_decode(text[idx:])
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                continue
        return None

    def summarize_stderr(self, raw_stderr, max_lines=2):
        """Extract a short human-readable error summary from CLI stderr output."""
        lines = [line.strip() for line in (raw_stderr or "").splitlines() if line.strip()]
        if not lines:
            return None
        summary = " | ".join(lines[:max_lines])
        return summary[:220]

    def set_indicator_label(self, label_text):
        """
        Set the tray indicator label using a fixed guide width.

        GNOME's AppIndicator rendering can clip dynamic labels if guide is empty.
        """
        try:
            self.indicator.set_label(label_text, INDICATOR_LABEL_GUIDE)
        except Exception:
            self.indicator.set_label(label_text, "")

    def safe_float(self, value):
        """Parse a numeric value safely; return None for non-numeric/invalid values."""
        if value is None:
            return None
        try:
            if isinstance(value, str):
                stripped = value.strip().replace("%", "")
                if not stripped:
                    return None
                numeric = float(stripped)
            else:
                numeric = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(numeric):
            return None
        return numeric

    def safe_percent(self, value):
        """Parse percentage value and clamp into [0, 100]."""
        numeric = self.safe_float(value)
        if numeric is None:
            return 0.0
        return max(0.0, min(100.0, numeric))

    def provider_used_percent(self, provider_data):
        """Safely extract primary used percentage for provider sorting."""
        usage = provider_data.get('usage') or {}
        if not isinstance(usage, dict):
            return 0.0
        primary = usage.get('primary') or {}
        if not isinstance(primary, dict):
            return 0.0
        return self.safe_percent(primary.get('usedPercent'))

    def make_progress_bar(self, percent_remaining, width=20):
        """
        Create a visual Unicode progress bar with color coding.

        Uses Unicode block characters for a smooth bar appearance
        that renders reliably in GTK menus.
        """
        percent_remaining = max(0.0, min(100.0, percent_remaining))

        if percent_remaining >= 50:
            color_char = '🟢'
        elif percent_remaining >= 20:
            color_char = '🟡'
        else:
            color_char = '🔴'

        # Use full block and shade characters for smooth bar
        filled = int((percent_remaining / 100) * width)
        bar = '█' * filled + '░' * (width - filled)

        return f"{color_char} [{bar}] {percent_remaining:.0f}%"

    def get_status_class(self, percent):
        """Get the CSS status class for a percentage."""
        if percent >= 50:
            return 'healthy'
        elif percent >= 20:
            return 'warning'
        else:
            return 'critical'

    def get_status_emoji(self, percent):
        """Get the status indicator emoji."""
        if percent >= 50: return '🟢'
        if percent >= 20: return '🟡'
        return '🔴'

    def build_error_menu(self, error_msg):
        """Build the menu for error states."""
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label=f"⚠️ {error_msg}")
        item.set_sensitive(False)
        menu.append(item)
        
        menu.append(Gtk.SeparatorMenuItem())
        refresh = Gtk.MenuItem(label="🔄 Retry Now")
        refresh.connect("activate", lambda w: self.trigger_refresh())
        menu.append(refresh)
        
        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="❌ Quit")
        quit_item.connect("activate", lambda w: Gtk.main_quit())
        menu.append(quit_item)
        
        menu.show_all()
        self.indicator.set_menu(menu)
        self.set_indicator_label("⚠️")

    def build_full_menu(self):
        """Build the rich, expandable main menu from provider data with modern UI."""
        menu = Gtk.Menu()
        lowest_primary = 100
        critical_id = None

        if self.partial_error_message:
            partial = Gtk.MenuItem(label=f"⚠️ Partial refresh: {self.partial_error_message}")
            partial.set_sensitive(False)
            menu.append(partial)
            menu.append(Gtk.SeparatorMenuItem())

        # Sort providers by usage (highest used first)
        sorted_data = sorted(
            self.provider_data,
            key=self.provider_used_percent,
            reverse=True
        )

        rendered_rows = 0
        for p_data in sorted_data:
            try:
                provider_raw = p_data.get('provider', '?')
                p_id = str(provider_raw).lower()
                usage = p_data.get('usage') or {}
                if not isinstance(usage, dict):
                    usage = {}

                config = PROVIDER_CONFIG.get(p_id, {'icon': '📊', 'name': p_id.upper(), 'url': None})
                primary = usage.get('primary') or {}
                if not isinstance(primary, dict):
                    primary = {}
                p_rem = 100.0 - self.safe_percent(primary.get('usedPercent'))

                # Track health of primary providers for the tray hub label
                if p_id in PRIMARY_PROVIDERS and p_rem < lowest_primary:
                    lowest_primary = p_rem
                    critical_id = p_id

                # Create provider header with emoji and status
                status_emoji = self.get_status_emoji(p_rem)
                header_label = f"{config['icon']} {config['name']}  {status_emoji} {p_rem:.0f}%"
                provider_root = Gtk.MenuItem(label=header_label)

                # Set tooltip with provider details
                tooltip_text = f"{config['name']}\nSession: {p_rem:.0f}% remaining"
                if primary.get('resetDescription'):
                    tooltip_text += f"\nResets: {primary.get('resetDescription')}"
                account_email = usage.get('accountEmail') or p_data.get('accountEmail')
                if account_email:
                    tooltip_text += f"\nAccount: {account_email}"
                provider_root.set_tooltip_text(tooltip_text)

                # Create submenu
                provider_menu = Gtk.Menu()
                provider_root.set_submenu(provider_menu)
                menu.append(provider_root)
                rendered_rows += 1

                # Account details
                if account_email:
                    mi = Gtk.MenuItem(label=f"📧 {account_email}")
                    mi.set_sensitive(False)
                    provider_menu.append(mi)
                    provider_menu.append(Gtk.SeparatorMenuItem())

                # Primary (Session) Usage
                session_bar = self.make_progress_bar(p_rem, width=self.sparkline_width)
                session_label = f"Session: {session_bar}"
                mi = Gtk.MenuItem(label=session_label)
                mi.set_sensitive(False)
                provider_menu.append(mi)

                # Add sparkline if we have history
                if self.history and CHARTS_AVAILABLE:
                    try:
                        history = self.history.get_history(p_id, hours=24)
                        if len(history) >= 2:
                            sparkline = UsageChart.render_sparkline_text(history, width=self.sparkline_width)
                            trend = UsageChart.calculate_trend(history)

                            if trend['direction'] == 'up':
                                trend_icon = '📈'
                            elif trend['direction'] == 'down':
                                trend_icon = '📉'
                            else:
                                trend_icon = '➡️'

                            trend_label = f"24h: {sparkline} {trend_icon} {trend['change']:+.0f}%"
                            ti = Gtk.MenuItem(label=trend_label)
                            ti.set_sensitive(False)
                            provider_menu.append(ti)
                        else:
                            msg = "⏳ Collecting usage data..." if len(history) == 1 else "⏳ Building usage history..."
                            ti = Gtk.MenuItem(label=msg)
                            ti.set_sensitive(False)
                            provider_menu.append(ti)
                    except Exception as e:
                        print(f"[UsageBar] Warning: Could not render chart for {p_id}: {e}")

                if primary.get('resetDescription'):
                    # Detail Mode: show specific timestamp
                    reset_text = f"⏰ {primary.get('resetDescription')}"
                    if self.show_details and primary.get('resetsAt'):
                        reset_text += f" ({primary.get('resetsAt')})"
                    ri = Gtk.MenuItem(label=f"    {reset_text}")
                    ri.set_sensitive(False)
                    provider_menu.append(ri)

                # Secondary (Weekly) Usage
                secondary = usage.get('secondary') or {}
                if isinstance(secondary, dict) and secondary:
                    sec_rem = 100.0 - self.safe_percent(secondary.get('usedPercent'))
                    mi = Gtk.MenuItem(label=f"Weekly:  {self.make_progress_bar(sec_rem, width=self.sparkline_width)}")
                    mi.set_sensitive(False)
                    provider_menu.append(mi)
                    if secondary.get('resetDescription'):
                        rm = Gtk.MenuItem(label=f"    ⏰ {secondary.get('resetDescription')}")
                        rm.set_sensitive(False)
                        provider_menu.append(rm)

                # Tertiary (Specific Model) Usage
                tertiary = usage.get('tertiary') or {}
                if isinstance(tertiary, dict) and tertiary:
                    tert_rem = 100.0 - self.safe_percent(tertiary.get('usedPercent'))
                    label = "Sonnet:" if p_id == 'claude' else "Other:"
                    mi = Gtk.MenuItem(label=f"{label}   {self.make_progress_bar(tert_rem, width=self.sparkline_width)}")
                    mi.set_sensitive(False)
                    provider_menu.append(mi)

                # Credit Balance
                creds = p_data.get('credits') or {}
                if isinstance(creds, dict) and creds.get('remaining') is not None:
                    provider_menu.append(Gtk.SeparatorMenuItem())
                    remaining = creds.get('remaining')
                    remaining_numeric = self.safe_float(remaining)
                    if remaining_numeric is not None:
                        credit_label = f"💰 ${remaining_numeric:.2f} remaining"
                    else:
                        credit_label = f"💰 {remaining} remaining"
                    mi = Gtk.MenuItem(label=credit_label)
                    mi.set_sensitive(False)
                    provider_menu.append(mi)

                # Technical details (Version, etc.)
                if self.show_details and p_data.get('version'):
                    provider_menu.append(Gtk.SeparatorMenuItem())
                    vi = Gtk.MenuItem(label=f"🏷 Version: {p_data.get('version')}")
                    vi.set_sensitive(False)
                    provider_menu.append(vi)

                # Dashboard Link
                if config.get('url'):
                    provider_menu.append(Gtk.SeparatorMenuItem())
                    oi = Gtk.MenuItem(label=f"🌐 Open {config['name']} Dashboard")
                    dashboard_url = config['url']
                    oi.connect("activate", lambda w, url=dashboard_url: webbrowser.open(url))
                    provider_menu.append(oi)
            except Exception as e:
                provider_name = str(p_data.get('provider', 'unknown'))
                print(f"[UsageBar] Warning: Failed to render provider '{provider_name}': {e}")
                fallback = Gtk.MenuItem(label=f"⚠️ {provider_name}: data unavailable")
                fallback.set_sensitive(False)
                menu.append(fallback)
                rendered_rows += 1

        if rendered_rows == 0:
            empty_item = Gtk.MenuItem(label="⚠️ No provider data available")
            empty_item.set_sensitive(False)
            menu.append(empty_item)

        # Bottom Menu Section
        menu.append(Gtk.SeparatorMenuItem())

        if self.last_refresh:
            time_str = self.last_refresh.strftime('%H:%M:%S')
            mi = Gtk.MenuItem(label=f"🕐 Last updated: {time_str}")
            mi.set_sensitive(False)
            menu.append(mi)

        refresh = Gtk.MenuItem(label="🔄 Refresh Now")
        refresh.connect("activate", lambda w: self.trigger_refresh())
        menu.append(refresh)

        menu.append(Gtk.SeparatorMenuItem())

        # Settings Submenu
        settings_menu = Gtk.Menu()
        settings_root = Gtk.MenuItem(label="⚙️ Settings")
        settings_root.set_submenu(settings_menu)
        menu.append(settings_root)

        detail_item = Gtk.CheckMenuItem(label="Show Technical Details")
        detail_item.set_active(self.show_details)
        detail_item.connect("toggled", self.on_detail_toggled)
        settings_menu.append(detail_item)

        menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label="❌ Quit UsageBar")
        quit_item.connect("activate", lambda w: Gtk.main_quit())
        menu.append(quit_item)

        menu.show_all()
        self.indicator.set_menu(menu)

        # Update Hub Label: Show status or critical percentage
        if critical_id:
            status_class = self.get_status_class(lowest_primary)
            if status_class == 'healthy':
                self.set_indicator_label("✅")
            else:
                emoji = '🟢' if status_class == 'healthy' else '🟡' if status_class == 'warning' else '🔴'
                self.set_indicator_label(f"{emoji} {lowest_primary:.0f}%")
        else:
            self.set_indicator_label("✅")

    def on_detail_toggled(self, widget):
        """Technical Detailed Mode toggle handler."""
        self.show_details = widget.get_active()
        self.save_settings()
        self.build_full_menu()

def main():
    """Application entry point."""
    app = UsageBarTray()
    try:
        Gtk.main()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
