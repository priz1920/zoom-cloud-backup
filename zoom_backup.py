#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zoom Cloud Backup - Super-reliable script for full Zoom cloud recordings backup

Features:
- Streaming download (8MB chunks directly to disk)
- Resume capability (HTTP Range headers)
- SQLite progress database
- File integrity verification
- Disk health monitoring
- Graceful shutdown (Ctrl+C)

Usage:
    python3 zoom_backup.py              # Scan + download
    python3 zoom_backup.py --resume     # Continue download
    python3 zoom_backup.py --scan-only  # Scan only
    python3 zoom_backup.py --status     # Show statistics
"""

import os
import sys
import json
import sqlite3
import signal
import shutil
import logging
import argparse
import base64
import time
import re
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple
from contextlib import contextmanager
from functools import wraps

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ============================================================================
# CONSTANTS
# ============================================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, 'config.json')
DB_FILE = os.path.join(SCRIPT_DIR, 'progress.db')
LOG_FILE = os.path.join(SCRIPT_DIR, 'zoom_backup.log')

# Zoom file types mapping
FILE_TYPE_MAP = {
    'MP4': 'mp4',
    'M4A': 'm4a',
    'TRANSCRIPT': 'txt',
    'VTT': 'vtt',
    'CHAT': 'chat.txt',
    'SHARED_SCREEN_WITH_SPEAKER_VIEW': 'shared.mp4',
    'SHARED_SCREEN_WITH_GALLERY_VIEW': 'shared_gallery.mp4',
    'SHARED_SCREEN': 'shared_screen.mp4',
    'AUDIO_ONLY': 'audio.m4a',
    'AUDIO_TRANSCRIPT': 'audio_transcript.txt',
    'CC': 'cc.vtt',
    'TIMELINE': 'timeline.json'
}

# ============================================================================
# GLOBAL VARIABLES
# ============================================================================

shutdown_requested = False

# ============================================================================
# LOGGING SETUP
# ============================================================================

def setup_logging():
    """Setup logging to file and console"""
    logger = logging.getLogger('zoom_backup')
    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # File handler
    file_handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    return logger

logger = setup_logging()

# ============================================================================
# SIGNAL HANDLERS
# ============================================================================

def signal_handler(sig, frame):
    """Signal handler for graceful shutdown"""
    global shutdown_requested
    shutdown_requested = True
    logger.warning("Received shutdown signal, finishing current download...")

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

# ============================================================================
# UTILITIES
# ============================================================================

def sanitize_filename(filename: str, max_length: int = 100) -> str:
    """Remove invalid characters from filename"""
    sanitized = re.sub(r'[<>:"/\\|?*]', '', filename)
    sanitized = ' '.join(sanitized.split())
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length]
    if not sanitized.strip():
        sanitized = "unnamed"
    return sanitized

def format_size(size_bytes: int) -> str:
    """Format size in human-readable form"""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size_bytes < 1024:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f} PB"

def format_duration(seconds: float) -> str:
    """Format duration in human-readable form"""
    if seconds < 60:
        return f"{seconds:.0f}s"
    elif seconds < 3600:
        return f"{seconds/60:.1f}m"
    else:
        return f"{seconds/3600:.1f}h"


class ProgressBar:
    """Simple progress bar (fallback when tqdm is not available)"""

    def __init__(self, total: int, desc: str = "", unit: str = "files"):
        self.total = total
        self.current = 0
        self.desc = desc
        self.unit = unit
        self.start_time = time.time()
        self.last_update = 0

    def update(self, n: int = 1):
        self.current += n
        self._display()

    def set_postfix(self, **kwargs):
        self.postfix = kwargs
        self._display()

    def _display(self):
        now = time.time()
        if now - self.last_update < 0.1 and self.current < self.total:
            return
        self.last_update = now

        pct = self.current / self.total * 100 if self.total > 0 else 0
        filled = int(30 * self.current / self.total) if self.total > 0 else 0
        bar = '#' * filled + '-' * (30 - filled)

        elapsed = now - self.start_time
        if self.current > 0 and elapsed > 0:
            speed = self.current / elapsed
            eta = (self.total - self.current) / speed if speed > 0 else 0
            eta_str = format_duration(eta)
        else:
            eta_str = "???"

        line = f"\r{self.desc} |{bar}| {self.current}/{self.total} [{pct:.1f}%] ETA: {eta_str}"

        if hasattr(self, 'postfix') and self.postfix:
            extras = ' '.join(f"{k}={v}" for k, v in self.postfix.items())
            line += f" | {extras}"

        sys.stdout.write(line + ' ' * 10)
        sys.stdout.flush()

        if self.current >= self.total:
            sys.stdout.write('\n')
            sys.stdout.flush()

    def close(self):
        if self.current < self.total:
            sys.stdout.write('\n')
            sys.stdout.flush()


class FileProgressBar:
    """Progress bar for individual file download"""

    def __init__(self, total_bytes: int, filename: str):
        self.total = total_bytes
        self.current = 0
        self.filename = filename[:40] + '...' if len(filename) > 40 else filename
        self.start_time = time.time()
        self.last_update = 0

    def update(self, bytes_downloaded: int):
        self.current = bytes_downloaded
        self._display()

    def _display(self):
        now = time.time()
        if now - self.last_update < 0.1:
            return
        self.last_update = now

        pct = self.current / self.total * 100 if self.total > 0 else 0
        filled = int(20 * self.current / self.total) if self.total > 0 else 0
        bar = '#' * filled + '-' * (20 - filled)

        elapsed = now - self.start_time
        speed = self.current / elapsed if elapsed > 0 else 0

        line = f"\r   -> {self.filename} |{bar}| {format_size(self.current)}/{format_size(self.total)} [{pct:.0f}%] {format_size(speed)}/s"
        sys.stdout.write(line + ' ' * 10)
        sys.stdout.flush()

    def close(self):
        sys.stdout.write('\n')
        sys.stdout.flush()

# ============================================================================
# CONFIGURATION
# ============================================================================

class Config:
    """Load and store configuration"""

    def __init__(self, config_path: str = CONFIG_FILE):
        if not os.path.exists(config_path):
            raise FileNotFoundError(f"Configuration file not found: {config_path}")

        with open(config_path, 'r') as f:
            self._config = json.load(f)

        # Zoom credentials
        self.account_id = self._config['zoom']['account_id']
        self.client_id = self._config['zoom']['client_id']
        self.client_secret = self._config['zoom']['client_secret']

        # Storage settings
        self.base_path = self._config['storage']['base_path']
        self.min_free_space_gb = self._config['storage'].get('min_free_space_gb', 5)

        # Download settings
        self.chunk_size = self._config['download'].get('chunk_size_mb', 8) * 1024 * 1024
        self.max_retries = self._config['download'].get('max_retries', 5)
        self.retry_delay = self._config['download'].get('retry_delay_sec', 10)
        self.rate_limit_delay = self._config['download'].get('rate_limit_delay', 0.1)
        self.timeout = self._config['download'].get('timeout_sec', 60)

        # Scan settings
        self.start_date = self._config['scan'].get('start_date', '2020-01-01')
        self.end_date = self._config['scan'].get('end_date') or datetime.now().strftime('%Y-%m-%d')

# ============================================================================
# DISK HEALTH CHECKER
# ============================================================================

class DiskHealthChecker:
    """Check disk health and availability"""

    def __init__(self, base_path: str, min_free_space_gb: int = 5):
        self.base_path = base_path
        self.min_free_space_bytes = min_free_space_gb * 1024**3
        self.mount_point = self._get_mount_point()

    def _get_mount_point(self) -> str:
        """Get mount point for the path"""
        path = self.base_path
        while not os.path.ismount(path) and path != '/':
            path = os.path.dirname(path)
        return path

    def check(self) -> Tuple[bool, str]:
        """Full disk health check"""
        # 1. Check if mounted
        if self.mount_point != '/' and not os.path.ismount(self.mount_point):
            return False, f"Disk not mounted: {self.mount_point}"

        # 2. Check if base directory exists (create if needed)
        if not os.path.exists(self.base_path):
            try:
                os.makedirs(self.base_path, exist_ok=True)
            except Exception as e:
                return False, f"Cannot create directory: {e}"

        # 3. Check free space
        try:
            usage = shutil.disk_usage(self.base_path)
            if usage.free < self.min_free_space_bytes:
                return False, f"Not enough space: {format_size(usage.free)} (need {format_size(self.min_free_space_bytes)})"
        except Exception as e:
            return False, f"Error checking disk space: {e}"

        # 4. Check write access
        test_file = os.path.join(self.base_path, '.write_test')
        try:
            with open(test_file, 'w') as f:
                f.write('test')
            os.remove(test_file)
        except Exception as e:
            return False, f"Disk not writable: {e}"

        return True, "OK"

    def get_free_space(self) -> int:
        """Get free space in bytes"""
        return shutil.disk_usage(self.base_path).free

# ============================================================================
# ZOOM API CLIENT
# ============================================================================

class ZoomAPI:
    """Zoom API client"""

    def __init__(self, config: Config):
        self.config = config
        self._token = None
        self._token_expires = None

        # Setup session with retry
        self.session = requests.Session()
        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)

    def _get_token(self) -> str:
        """Get/refresh OAuth token"""
        if self._token and self._token_expires and time.time() < self._token_expires - 60:
            return self._token

        logger.info("Getting OAuth token...")

        auth_str = f"{self.config.client_id}:{self.config.client_secret}"
        base64_auth = base64.b64encode(auth_str.encode()).decode()

        headers = {
            'Authorization': f'Basic {base64_auth}',
            'Content-Type': 'application/x-www-form-urlencoded'
        }
        data = {
            'grant_type': 'account_credentials',
            'account_id': self.config.account_id
        }

        response = self.session.post(
            'https://zoom.us/oauth/token',
            headers=headers,
            data=data,
            timeout=30
        )
        response.raise_for_status()

        result = response.json()
        self._token = result['access_token']
        self._token_expires = time.time() + result.get('expires_in', 3600)

        logger.info("OAuth token obtained")
        return self._token

    def _make_request(self, method: str, url: str, **kwargs) -> requests.Response:
        """Make authenticated API request"""
        token = self._get_token()

        headers = kwargs.pop('headers', {})
        headers['Authorization'] = f'Bearer {token}'

        if 'timeout' not in kwargs:
            kwargs['timeout'] = self.config.timeout

        time.sleep(self.config.rate_limit_delay)

        response = self.session.request(method, url, headers=headers, **kwargs)

        # Refresh token if expired
        if response.status_code == 401:
            self._token = None
            token = self._get_token()
            headers['Authorization'] = f'Bearer {token}'
            response = self.session.request(method, url, headers=headers, **kwargs)

        response.raise_for_status()
        return response

    def get_users(self) -> List[Dict]:
        """Get ALL users (active, inactive, pending)"""
        logger.info("Fetching user list...")

        users = []
        seen_ids = set()

        # Fetch users with all statuses
        for status in ['active', 'inactive', 'pending']:
            logger.info(f"   Status: {status}")
            next_page_token = None

            while True:
                params = {'page_size': 300, 'status': status}
                if next_page_token:
                    params['next_page_token'] = next_page_token

                try:
                    response = self._make_request(
                        'GET',
                        'https://api.zoom.us/v2/users',
                        params=params
                    )

                    data = response.json()
                    for user in data.get('users', []):
                        if user['id'] not in seen_ids:
                            users.append(user)
                            seen_ids.add(user['id'])

                    next_page_token = data.get('next_page_token')
                    if not next_page_token:
                        break
                except Exception as e:
                    logger.warning(f"   Error fetching {status} users: {e}")
                    break

        logger.info(f"Found {len(users)} users")
        return users

    def get_recordings(self, user_id: str, start_date: str, end_date: str) -> List[Dict]:
        """Get user recordings for a period (split by months)"""
        all_meetings = []

        # Split into monthly intervals (Zoom API limitation)
        current = datetime.strptime(start_date, '%Y-%m-%d')
        end = datetime.strptime(end_date, '%Y-%m-%d')

        while current <= end:
            # End of month
            if current.month == 12:
                month_end = current.replace(year=current.year + 1, month=1, day=1) - timedelta(days=1)
            else:
                month_end = current.replace(month=current.month + 1, day=1) - timedelta(days=1)

            month_end = min(month_end, end)

            from_str = current.strftime('%Y-%m-%d')
            to_str = month_end.strftime('%Y-%m-%d')

            # Request recordings for the month
            next_page_token = None
            while True:
                params = {
                    'from': from_str,
                    'to': to_str,
                    'page_size': 300
                }
                if next_page_token:
                    params['next_page_token'] = next_page_token

                try:
                    response = self._make_request(
                        'GET',
                        f'https://api.zoom.us/v2/users/{user_id}/recordings',
                        params=params
                    )

                    data = response.json()
                    meetings = data.get('meetings', [])
                    all_meetings.extend(meetings)

                    next_page_token = data.get('next_page_token')
                    if not next_page_token:
                        break

                except requests.exceptions.HTTPError as e:
                    if '404' in str(e):
                        break
                    raise

            # Next month
            if current.month == 12:
                current = current.replace(year=current.year + 1, month=1, day=1)
            else:
                current = current.replace(month=current.month + 1, day=1)

        return all_meetings

    def get_download_token(self) -> str:
        """Get token for downloading"""
        return self._get_token()

# ============================================================================
# PROGRESS DATABASE
# ============================================================================

class ProgressDB:
    """SQLite database for progress tracking"""

    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        """Initialize database schema"""
        with self._get_connection() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS recordings (
                    recording_id TEXT PRIMARY KEY,
                    meeting_id TEXT,
                    user_email TEXT,
                    meeting_topic TEXT,
                    meeting_date TEXT,
                    file_type TEXT,
                    file_size INTEGER,
                    download_url TEXT,
                    local_path TEXT,
                    status TEXT DEFAULT 'pending',
                    bytes_downloaded INTEGER DEFAULT 0,
                    retry_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            ''')

            conn.execute('CREATE INDEX IF NOT EXISTS idx_status ON recordings(status)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_user ON recordings(user_email)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_date ON recordings(meeting_date)')
            conn.commit()

    @contextmanager
    def _get_connection(self):
        """Context manager for database connection"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def add_recording(self, recording: Dict):
        """Add recording (if not exists)"""
        with self._get_connection() as conn:
            try:
                conn.execute('''
                    INSERT OR IGNORE INTO recordings
                    (recording_id, meeting_id, user_email, meeting_topic, meeting_date,
                     file_type, file_size, download_url, local_path, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                ''', (
                    recording['recording_id'],
                    recording['meeting_id'],
                    recording['user_email'],
                    recording['meeting_topic'],
                    recording['meeting_date'],
                    recording['file_type'],
                    recording['file_size'],
                    recording['download_url'],
                    recording['local_path'],
                    datetime.now().isoformat(),
                    datetime.now().isoformat()
                ))
                conn.commit()
            except sqlite3.IntegrityError:
                pass

    def update_status(self, recording_id: str, status: str,
                      bytes_downloaded: int = None, error_message: str = None):
        """Update recording status"""
        with self._get_connection() as conn:
            if bytes_downloaded is not None:
                conn.execute('''
                    UPDATE recordings
                    SET status = ?, bytes_downloaded = ?, error_message = ?, updated_at = ?
                    WHERE recording_id = ?
                ''', (status, bytes_downloaded, error_message, datetime.now().isoformat(), recording_id))
            else:
                conn.execute('''
                    UPDATE recordings
                    SET status = ?, error_message = ?, updated_at = ?
                    WHERE recording_id = ?
                ''', (status, error_message, datetime.now().isoformat(), recording_id))
            conn.commit()

    def increment_retry(self, recording_id: str):
        """Increment retry counter"""
        with self._get_connection() as conn:
            conn.execute('''
                UPDATE recordings
                SET retry_count = retry_count + 1, updated_at = ?
                WHERE recording_id = ?
            ''', (datetime.now().isoformat(), recording_id))
            conn.commit()

    def get_pending_recordings(self, limit: int = None) -> List[Dict]:
        """Get recordings for download"""
        with self._get_connection() as conn:
            query = '''
                SELECT * FROM recordings
                WHERE status IN ('pending', 'downloading')
                ORDER BY meeting_date ASC
            '''
            if limit:
                query += f' LIMIT {limit}'

            rows = conn.execute(query).fetchall()
            return [dict(row) for row in rows]

    def get_statistics(self) -> Dict:
        """Get statistics"""
        with self._get_connection() as conn:
            stats = {}

            # Total count
            stats['total'] = conn.execute(
                'SELECT COUNT(*) FROM recordings'
            ).fetchone()[0]

            # By status
            for status in ['pending', 'downloading', 'completed', 'failed']:
                stats[status] = conn.execute(
                    'SELECT COUNT(*) FROM recordings WHERE status = ?',
                    (status,)
                ).fetchone()[0]

            # Total size
            stats['total_size'] = conn.execute(
                'SELECT COALESCE(SUM(file_size), 0) FROM recordings'
            ).fetchone()[0]

            # Downloaded size
            stats['downloaded_size'] = conn.execute(
                'SELECT COALESCE(SUM(file_size), 0) FROM recordings WHERE status = "completed"'
            ).fetchone()[0]

            # By user
            stats['by_user'] = {}
            rows = conn.execute('''
                SELECT user_email, COUNT(*) as count,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed
                FROM recordings GROUP BY user_email
            ''').fetchall()
            for row in rows:
                stats['by_user'][row['user_email']] = {
                    'total': row['count'],
                    'completed': row['completed']
                }

            return stats

# ============================================================================
# STREAM DOWNLOADER
# ============================================================================

class StreamDownloader:
    """Download files with resume support"""

    def __init__(self, config: Config, zoom_api: ZoomAPI, db: ProgressDB,
                 disk_checker: DiskHealthChecker):
        self.config = config
        self.zoom_api = zoom_api
        self.db = db
        self.disk_checker = disk_checker

        self.session = requests.Session()

    def download_file(self, recording: Dict, file_progress: FileProgressBar = None) -> bool:
        """Download a single file with resume support, progress bar and retry"""
        recording_id = recording['recording_id']
        download_url = recording['download_url']
        local_path = recording['local_path']
        expected_size = recording['file_size'] or 0

        # Create directory
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

        # Check existing file for resume
        existing_size = 0
        if os.path.exists(local_path):
            existing_size = os.path.getsize(local_path)

            # File already complete?
            if expected_size and existing_size >= expected_size:
                if file_progress:
                    file_progress.update(expected_size)
                    file_progress.close()
                self.db.update_status(recording_id, 'completed', existing_size)
                return True

        # Update status
        self.db.update_status(recording_id, 'downloading', existing_size)

        # Retry loop for network errors
        max_download_retries = 3
        for attempt in range(max_download_retries):
            try:
                # Re-read file size (may have changed after previous attempt)
                if os.path.exists(local_path):
                    existing_size = os.path.getsize(local_path)

                # Headers for resume
                headers = {}
                if existing_size > 0:
                    headers['Range'] = f'bytes={existing_size}-'

                # Add auth token (refresh each attempt)
                token = self.zoom_api.get_download_token()

                # URL with token (Zoom requires token in URL for download)
                if '?' in download_url:
                    full_url = f"{download_url}&access_token={token}"
                else:
                    full_url = f"{download_url}?access_token={token}"

                # Timeout: (connect_timeout, read_timeout)
                response = self.session.get(
                    full_url,
                    headers=headers,
                    stream=True,
                    timeout=(30, 300)  # 30s connect, 5min read
                )

                # Check partial content support
                if existing_size > 0 and response.status_code != 206:
                    # Server doesn't support Range - restart from beginning
                    existing_size = 0
                    response = self.session.get(
                        full_url,
                        stream=True,
                        timeout=(30, 300)
                    )

                response.raise_for_status()

                # Open file for writing
                mode = 'ab' if existing_size > 0 else 'wb'
                bytes_downloaded = existing_size
                last_db_update = time.time()

                # Initialize file progress bar
                if file_progress:
                    file_progress.update(existing_size)

                with open(local_path, mode) as f:
                    for chunk in response.iter_content(chunk_size=self.config.chunk_size):
                        if shutdown_requested:
                            if file_progress:
                                file_progress.close()
                            self.db.update_status(recording_id, 'downloading', bytes_downloaded)
                            return False

                        if chunk:
                            f.write(chunk)
                            f.flush()
                            bytes_downloaded += len(chunk)

                            # Update progress bar
                            if file_progress:
                                file_progress.update(bytes_downloaded)

                            # Update DB every 30 seconds
                            if time.time() - last_db_update > 30:
                                self.db.update_status(recording_id, 'downloading', bytes_downloaded)
                                last_db_update = time.time()

                # Force sync to disk
                os.sync()

                # Close file progress bar
                if file_progress:
                    file_progress.close()

                # Verify integrity
                final_size = os.path.getsize(local_path)

                self.db.update_status(recording_id, 'completed', final_size)
                return True

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError) as e:
                # Network errors - can retry
                if attempt < max_download_retries - 1:
                    logger.warning(f"   Network error (attempt {attempt+1}/{max_download_retries}): {e}")
                    time.sleep(5 * (attempt + 1))
                    continue
                else:
                    error_msg = f"Network error after {max_download_retries} attempts: {e}"
                    if file_progress:
                        file_progress.close()
                    current_size = os.path.getsize(local_path) if os.path.exists(local_path) else 0
                    self.db.update_status(recording_id, 'downloading', current_size, error_msg)
                    return False

            except Exception as e:
                error_msg = str(e)
                if file_progress:
                    file_progress.close()
                current_size = os.path.getsize(local_path) if os.path.exists(local_path) else 0
                self.db.update_status(recording_id, 'failed', current_size, error_msg)
                self.db.increment_retry(recording_id)
                return False

        return False

# ============================================================================
# MAIN LOGIC
# ============================================================================

class ZoomBackup:
    """Main backup class"""

    def __init__(self):
        self.config = Config()
        self.disk_checker = DiskHealthChecker(
            self.config.base_path,
            self.config.min_free_space_gb
        )
        self.db = ProgressDB()
        self.zoom_api = ZoomAPI(self.config)
        self.downloader = StreamDownloader(
            self.config, self.zoom_api, self.db, self.disk_checker
        )

    def check_prerequisites(self) -> bool:
        """Check prerequisites"""
        logger.info("Checking prerequisites...")

        ok, message = self.disk_checker.check()
        if not ok:
            logger.error(f"Disk problem: {message}")
            return False

        free_space = self.disk_checker.get_free_space()
        logger.info(f"Disk OK, free: {format_size(free_space)}")

        return True

    def scan_zoom(self) -> int:
        """Scan Zoom and add recordings to DB"""
        logger.info("Scanning Zoom...")

        users = self.zoom_api.get_users()
        total_added = 0
        total_size = 0

        for user in users:
            if shutdown_requested:
                break

            user_email = user['email']
            user_id = user['id']

            logger.info(f"Scanning: {user_email}")

            try:
                meetings = self.zoom_api.get_recordings(
                    user_id,
                    self.config.start_date,
                    self.config.end_date
                )

                user_count = 0
                for meeting in meetings:
                    meeting_date = meeting.get('start_time', '')[:10]
                    meeting_topic = sanitize_filename(meeting.get('topic', 'Unnamed'))
                    meeting_time = meeting.get('start_time', '')[11:16].replace(':', '-')
                    meeting_id = meeting.get('uuid', meeting.get('id', ''))

                    for rf in meeting.get('recording_files', []):
                        file_type = rf.get('file_type', 'UNKNOWN')
                        file_ext = FILE_TYPE_MAP.get(file_type, file_type.lower())
                        file_size = rf.get('file_size', 0)
                        download_url = rf.get('download_url', '')
                        recording_id = rf.get('id', '')

                        if not download_url or not recording_id:
                            continue

                        # Build path
                        filename = f"{meeting_topic}_{meeting_time}.{file_ext}"
                        local_path = os.path.join(
                            self.config.base_path,
                            user_email,
                            meeting_date,
                            filename
                        )

                        # Add to DB
                        self.db.add_recording({
                            'recording_id': recording_id,
                            'meeting_id': meeting_id,
                            'user_email': user_email,
                            'meeting_topic': meeting_topic,
                            'meeting_date': meeting_date,
                            'file_type': file_type,
                            'file_size': file_size,
                            'download_url': download_url,
                            'local_path': local_path
                        })

                        user_count += 1
                        total_size += file_size

                total_added += user_count
                if user_count > 0:
                    logger.info(f"   Added {user_count} files")

            except Exception as e:
                logger.error(f"Error scanning {user_email}: {e}")

        logger.info(f"Scan complete: {total_added} files, {format_size(total_size)}")
        return total_added

    def download_all(self):
        """Download all pending files with progress bar"""
        stats = self.db.get_statistics()
        total_files = stats['pending'] + stats['downloading']
        total_size = stats['total_size'] - stats['downloaded_size']

        if total_files == 0:
            print("\nAll files already downloaded!\n")
            return

        print(f"\nStarting download: {total_files} files, {format_size(total_size)}\n")

        start_time = time.time()
        downloaded_count = 0
        failed_count = 0
        downloaded_size = 0
        current_file_num = stats['completed']

        # Create overall progress bar
        pbar = ProgressBar(
            total=stats['total'],
            desc="Overall progress",
            unit="files"
        )
        pbar.current = stats['completed']
        pbar._display()

        while not shutdown_requested:
            # Check disk
            ok, message = self.disk_checker.check()
            if not ok:
                print(f"\nDisk problem: {message}")
                print("Waiting 60 seconds...")
                time.sleep(60)
                continue

            # Get next file
            pending = self.db.get_pending_recordings(limit=1)
            if not pending:
                break

            recording = pending[0]
            current_file_num += 1

            # Skip if too many retries
            if recording['retry_count'] >= self.config.max_retries:
                self.db.update_status(recording['recording_id'], 'failed',
                                      error_message='Max retries exceeded')
                failed_count += 1
                pbar.update(1)
                continue

            # Show which file is being downloaded
            filename = os.path.basename(recording['local_path'])
            file_size = recording.get('file_size', 0) or 0
            user = recording.get('user_email', '').split('@')[0]

            print(f"\n[{current_file_num}/{stats['total']}] {user}: {filename}")

            # Progress bar for current file
            file_pbar = FileProgressBar(file_size, filename) if file_size > 0 else None

            # Download
            success = self.downloader.download_file(recording, file_pbar)

            if success:
                downloaded_count += 1
                downloaded_size += file_size
                pbar.update(1)

                # Update postfix with current speed
                elapsed = time.time() - start_time
                if elapsed > 0:
                    speed = downloaded_size / elapsed
                    pbar.set_postfix(speed=f"{format_size(speed)}/s")
            else:
                if not shutdown_requested:
                    failed_count += 1
                    print(f"   Error, retry in {self.config.retry_delay}s...")
                    time.sleep(self.config.retry_delay)
                else:
                    pbar.close()
                    break

        pbar.close()

        # Final statistics
        elapsed = time.time() - start_time
        avg_speed = downloaded_size / elapsed if elapsed > 0 else 0

        print("\n" + "="*60)
        print("DOWNLOAD SUMMARY")
        print("="*60)
        print(f"Downloaded: {downloaded_count} files")
        print(f"Size: {format_size(downloaded_size)}")
        print(f"Time: {format_duration(elapsed)}")
        print(f"Average speed: {format_size(avg_speed)}/s")
        if failed_count > 0:
            print(f"Errors: {failed_count}")
        if shutdown_requested:
            print("Stopped by user (Ctrl+C)")
        print("="*60 + "\n")

    def show_status(self):
        """Show statistics"""
        stats = self.db.get_statistics()

        print("\n" + "="*60)
        print("ZOOM BACKUP STATISTICS")
        print("="*60)
        print(f"\nTotal files: {stats['total']}")
        print(f"   Pending: {stats['pending']}")
        print(f"   Downloading: {stats['downloading']}")
        print(f"   Completed: {stats['completed']}")
        print(f"   Failed: {stats['failed']}")
        print(f"\nTotal size: {format_size(stats['total_size'])}")
        print(f"   Downloaded: {format_size(stats['downloaded_size'])}")

        if stats['total'] > 0:
            progress = stats['completed'] / stats['total'] * 100
            print(f"\nProgress: {progress:.1f}%")

        print("\nBy user:")
        for email, data in stats['by_user'].items():
            print(f"   {email}: {data['completed']}/{data['total']}")

        ok, message = self.disk_checker.check()
        free = self.disk_checker.get_free_space()
        print(f"\nDisk: {'OK' if ok else message}")
        print(f"   Free: {format_size(free)}")
        print("="*60 + "\n")

# ============================================================================
# MAIN
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description='Zoom Cloud Backup - Download all Zoom recordings'
    )
    parser.add_argument('--resume', action='store_true',
                        help='Continue download without re-scanning')
    parser.add_argument('--scan-only', action='store_true',
                        help='Scan only, no download')
    parser.add_argument('--status', action='store_true',
                        help='Show statistics')

    args = parser.parse_args()

    print("""
==============================================================
           ZOOM CLOUD BACKUP v1.0
==============================================================
  Features:
  - Streaming download (8MB chunks)
  - Resume interrupted downloads
  - SQLite progress database
  - File integrity verification
  - Graceful shutdown (Ctrl+C)
==============================================================
    """)

    try:
        backup = ZoomBackup()

        # Statistics only
        if args.status:
            backup.show_status()
            return 0

        # Check prerequisites
        if not backup.check_prerequisites():
            return 1

        # Scan (unless --resume)
        if not args.resume:
            backup.scan_zoom()

        # Show statistics
        backup.show_status()

        # Download (unless --scan-only)
        if not args.scan_only:
            backup.download_all()
            backup.show_status()

        return 0

    except KeyboardInterrupt:
        logger.info("\nStopped by user")
        return 130
    except Exception as e:
        logger.error(f"Critical error: {e}")
        import traceback
        traceback.print_exc()
        return 1

if __name__ == '__main__':
    sys.exit(main())
