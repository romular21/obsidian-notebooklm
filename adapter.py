#!/usr/bin/env python3
"""
Obsidian → Google Doc Adapter for NotebookLM

Watches specified folders in your Obsidian vault and automatically
updates a Google Doc with their contents. Then you just click Sync
in NotebookLM once.

Usage:
    python adapter.py --vault /path/to/vault --folders "folder1,folder2" --doc-id YOUR_DOC_ID
    python adapter.py --config config.yaml
"""

import os
import sys
import time
import argparse
import hashlib
from pathlib import Path
from datetime import datetime
from typing import Optional
import yaml

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileModifiedEvent, FileCreatedEvent, FileDeletedEvent
except ImportError:
    print("Installing watchdog...")
    os.system(f"{sys.executable} -m pip install watchdog")
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileModifiedEvent, FileCreatedEvent, FileDeletedEvent

try:
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
except ImportError:
    print("Installing Google API libraries...")
    os.system(f"{sys.executable} -m pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib")
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build


SCOPES = ['https://www.googleapis.com/auth/documents']


class GoogleDocUpdater:
    """Handles Google Doc API interactions."""
    
    def __init__(self, credentials_path: str = 'credentials.json', token_path: str = 'token.json'):
        self.credentials_path = credentials_path
        self.token_path = token_path
        self.service = None
        self._authenticate()
    
    def _authenticate(self):
        """Authenticate with Google API."""
        creds = None
        
        if os.path.exists(self.token_path):
            creds = Credentials.from_authorized_user_file(self.token_path, SCOPES)
        
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not os.path.exists(self.credentials_path):
                    print(f"\n❌ Missing {self.credentials_path}")
                    print("   See README.md for setup instructions")
                    sys.exit(1)
                
                flow = InstalledAppFlow.from_client_secrets_file(self.credentials_path, SCOPES)
                creds = flow.run_local_server(port=0)
            
            with open(self.token_path, 'w') as token:
                token.write(creds.to_json())
        
        self.service = build('docs', 'v1', credentials=creds)
        print("✅ Authenticated with Google Docs API")
    
    def clear_and_update(self, doc_id: str, content: str):
        """Clear the document and write new content."""
        try:
            # Get current document to find content length
            doc = self.service.documents().get(documentId=doc_id).execute()
            
            # Calculate end index (document always has at least 1 character)
            body_content = doc.get('body', {}).get('content', [])
            end_index = 1
            for element in body_content:
                if 'endIndex' in element:
                    end_index = max(end_index, element['endIndex'])
            
            requests = []
            
            # Delete existing content (if any beyond the initial newline)
            # Need at least 2 chars difference to have something to delete
            if end_index > 2:
                requests.append({
                    'deleteContentRange': {
                        'range': {
                            'startIndex': 1,
                            'endIndex': end_index - 1
                        }
                    }
                })
            
            # Insert new content
            if content:
                requests.append({
                    'insertText': {
                        'location': {'index': 1},
                        'text': content
                    }
                })
            
            if requests:
                self.service.documents().batchUpdate(
                    documentId=doc_id,
                    body={'requests': requests}
                ).execute()
            
            return True
            
        except Exception as e:
            print(f"❌ Error updating Google Doc: {e}")
            return False


class ObsidianWatcher(FileSystemEventHandler):
    """Watches Obsidian folders for changes."""
    
    def __init__(self, vault_path: str, folders: list[str], doc_updater: GoogleDocUpdater, 
                 doc_id: str, debounce_seconds: float = 2.0):
        self.vault_path = Path(vault_path)
        self.folders = folders
        self.doc_updater = doc_updater
        self.doc_id = doc_id
        self.debounce_seconds = debounce_seconds
        self.last_update = 0
        self.pending_update = False
        self.content_hash = ""
    
    def _get_watched_paths(self) -> list[Path]:
        """Get list of paths to watch."""
        paths = []
        for folder in self.folders:
            folder_path = self.vault_path / folder
            if folder_path.exists():
                paths.append(folder_path)
            else:
                print(f"⚠️  Folder not found: {folder_path}")
        return paths
    
    def _collect_markdown_files(self) -> list[Path]:
        """Collect all .md files from watched folders."""
        files = []
        for folder in self.folders:
            folder_path = self.vault_path / folder
            if folder_path.exists():
                files.extend(sorted(folder_path.rglob('*.md')))
        return files
    
    def _build_content(self) -> str:
        """Build aggregated content from all markdown files."""
        files = self._collect_markdown_files()
        
        if not files:
            return "# No markdown files found\n"
        
        parts = []
        parts.append(f"# Obsidian Vault Export")
        parts.append(f"**Updated:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        parts.append(f"**Files:** {len(files)}")
        parts.append(f"**Folders:** {', '.join(self.folders)}")
        parts.append("\n---\n")
        
        for file_path in files:
            relative_path = file_path.relative_to(self.vault_path)
            try:
                content = file_path.read_text(encoding='utf-8')
                
                parts.append(f"\n## 📄 {relative_path}\n")
                parts.append(content)
                parts.append("\n\n---\n")
                
            except Exception as e:
                parts.append(f"\n## ❌ {relative_path}\n")
                parts.append(f"Error reading file: {e}\n")
                parts.append("\n---\n")
        
        return '\n'.join(parts)
    
    def _should_update(self, content: str) -> bool:
        """Check if content has actually changed."""
        new_hash = hashlib.md5(content.encode()).hexdigest()
        if new_hash != self.content_hash:
            self.content_hash = new_hash
            return True
        return False
    
    def sync_now(self):
        """Force sync to Google Doc."""
        target_name = getattr(self, 'target_name', 'Default')
        
        content = self._build_content()
        
        if not self._should_update(content):
            print(f"   [{target_name}] No changes detected, skipping")
            return
        
        if self.doc_updater.clear_and_update(self.doc_id, content):
            self.last_update = time.time()
            files_count = len(self._collect_markdown_files())
            print(f"✅ [{target_name}] Synced {files_count} files ({len(content):,} chars)")
            print(f"   Doc: https://docs.google.com/document/d/{self.doc_id}")
        else:
            print(f"❌ [{target_name}] Sync failed")
    
    def _handle_change(self, event):
        """Handle file system changes with debouncing."""
        if not event.src_path.endswith('.md'):
            return
        
        # Check if file is in watched folders
        try:
            rel_path = Path(event.src_path).relative_to(self.vault_path)
            folder = rel_path.parts[0] if rel_path.parts else None
            if folder not in self.folders:
                return
        except ValueError:
            return
        
        current_time = time.time()
        if current_time - self.last_update < self.debounce_seconds:
            self.pending_update = True
            return
        
        target_name = getattr(self, 'target_name', 'Default')
        event_type = type(event).__name__.replace('Event', '').lower()
        print(f"\n📝 [{target_name}] {event_type}: {Path(event.src_path).name}")
        self.sync_now()
    
    def on_modified(self, event):
        if not event.is_directory:
            self._handle_change(event)
    
    def on_created(self, event):
        if not event.is_directory:
            self._handle_change(event)
    
    def on_deleted(self, event):
        if not event.is_directory:
            self._handle_change(event)
    
    def check_pending(self):
        """Check and process pending updates."""
        if self.pending_update:
            current_time = time.time()
            if current_time - self.last_update >= self.debounce_seconds:
                self.pending_update = False
                self.sync_now()


def load_config(config_path: str) -> dict:
    """Load configuration from YAML file."""
    with open(config_path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser(
        description='Obsidian → Google Doc Adapter for NotebookLM',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python adapter.py --vault ~/Documents/Obsidian --folders "Projects,Notes" --doc-id abc123
  python adapter.py --config config.yaml
  python adapter.py --vault ~/vault --folders "Work" --doc-id abc123 --once
        """
    )
    
    parser.add_argument('--config', '-c', help='Path to config YAML file')
    parser.add_argument('--vault', '-v', help='Path to Obsidian vault')
    parser.add_argument('--folders', '-f', help='Comma-separated list of folders to watch')
    parser.add_argument('--doc-id', '-d', help='Google Doc ID to update')
    parser.add_argument('--credentials', default='credentials.json', help='Path to Google credentials.json')
    parser.add_argument('--once', action='store_true', help='Sync once and exit (no watching)')
    parser.add_argument('--debounce', type=float, default=2.0, help='Debounce seconds (default: 2)')
    
    args = parser.parse_args()
    
    # Load config
    targets = []
    vault_path = None
    credentials_path = args.credentials
    debounce = args.debounce
    
    if args.config:
        config = load_config(args.config)
        vault_path = config.get('vault_path', args.vault)
        credentials_path = config.get('credentials_path', args.credentials)
        debounce = config.get('debounce_seconds', args.debounce)
        
        # Check for multi-target config
        if 'targets' in config:
            for t in config['targets']:
                targets.append({
                    'name': t.get('name', 'Unnamed'),
                    'folders': t.get('folders', []),
                    'doc_id': t.get('doc_id')
                })
        else:
            # Single target (backward compatible)
            targets.append({
                'name': 'Default',
                'folders': config.get('folders', []),
                'doc_id': config.get('doc_id', args.doc_id)
            })
    else:
        vault_path = args.vault
        folders = [f.strip() for f in args.folders.split(',')] if args.folders else []
        targets.append({
            'name': 'Default',
            'folders': folders,
            'doc_id': args.doc_id
        })
    
    # Validate
    if not vault_path:
        print("❌ Missing --vault path")
        sys.exit(1)
    
    vault_path = os.path.expanduser(vault_path)
    
    if not os.path.exists(vault_path):
        print(f"❌ Vault path not found: {vault_path}")
        sys.exit(1)
    
    # Validate targets
    for t in targets:
        if not t['folders']:
            print(f"❌ Target '{t['name']}' has no folders")
            sys.exit(1)
        if not t['doc_id']:
            print(f"❌ Target '{t['name']}' has no doc_id")
            sys.exit(1)
    
    print(f"""
╔══════════════════════════════════════════════════════════════╗
║         Obsidian → Google Doc Adapter for NotebookLM         ║
╚══════════════════════════════════════════════════════════════╝

📁 Vault: {vault_path}
📊 Targets: {len(targets)}
""")
    
    for t in targets:
        print(f"   📄 {t['name']}: {', '.join(t['folders'])}")
    print()
    
    # Initialize
    doc_updater = GoogleDocUpdater(credentials_path)
    
    watchers = []
    for t in targets:
        watcher = ObsidianWatcher(vault_path, t['folders'], doc_updater, t['doc_id'], debounce)
        watcher.target_name = t['name']
        watchers.append(watcher)
    
    # Initial sync for all targets
    for watcher in watchers:
        print(f"🔄 [{watcher.target_name}] Syncing...")
        watcher.sync_now()
    
    if args.once:
        print("\n✅ Single sync complete")
        return
    
    # Start watching
    observer = Observer()
    
    for watcher in watchers:
        watched_paths = watcher._get_watched_paths()
        for path in watched_paths:
            observer.schedule(watcher, str(path), recursive=True)
            print(f"👁️  [{watcher.target_name}] Watching: {path}")
    
    observer.start()
    print(f"\n🚀 Watching for changes... (Ctrl+C to stop)\n")
    
    try:
        while True:
            time.sleep(1)
            for watcher in watchers:
                watcher.check_pending()
    except KeyboardInterrupt:
        print("\n\n👋 Stopping...")
        observer.stop()
    
    observer.join()
    print("✅ Done")


if __name__ == '__main__':
    main()
