"""Typed client requests for the trusted Rig supervisor, never shell commands.

This boundary accepts agent intent only. Deployment supplies binaries, identities,
state paths and isolation profiles; agents cannot choose any of them.
"""
from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass

HOST_PATTERN = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')


def configured_hosts():
    """The rig worker ids clients may target (``RIG_CLIENT_HOSTS``, comma-separated).

    The supervisor's services always set it from the worker manifest; the guest's pre-check
    runs without it and checks the shape only."""
    hosts = frozenset(h.strip() for h in os.environ.get('RIG_CLIENT_HOSTS', '').split(',') if h.strip())
    return hosts or None
ACTIONS = frozenset({'start', 'status', 'logs', 'stop', 'mcp', 'alttester'})
MCP_TOOLS = frozenset({
    'screenshot', 'get_player_state', 'get_scene_state', 'get_scene_content_stats',
    'get_scene_content_breakdown', 'get_performance_stats', 'get_scene_logs',
    'list_scene_entities', 'get_entity_details', 'teleport', 'move_to', 'walk',
    'look_at', 'set_camera_mode', 'set_camera_pose', 'send_chat', 'reload_scene',
    'trigger_emote', 'click_entity',
})
ALT_ACTIONS = frozenset({
    'find_object', 'find_objects', 'find_object_at_coordinates', 'get_all_elements',
    'get_text', 'set_text', 'click', 'tap', 'key_down', 'key_up', 'press_key',
    'press_keys', 'move_mouse', 'scroll', 'swipe', 'begin_touch', 'move_touch',
    'end_touch', 'screenshot',
})
BASE_DOMAIN = 'dcl.one'
MAX_DURATION_SECONDS = 900


@dataclass(frozen=True)
class ClientRequest:
    host: str
    action: str
    x: int = 0
    y: int = 0
    duration_seconds: int = 300
    interaction_json: str | None = None

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict):
            raise ValueError('Rig request must be a JSON object')
        host, action = value.get('host'), value.get('action')
        hosts = configured_hosts()
        if not isinstance(host, str) or not HOST_PATTERN.fullmatch(host) or (hosts is not None and host not in hosts):
            raise ValueError('Rig client host must be one of the configured rig workers')
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError('Unsupported Rig client action')
        allowed = {'host', 'action'}
        if action == 'start':
            allowed |= {'position', 'duration_seconds'}
        if action in ('mcp', 'alttester'):
            allowed |= {'method', 'arguments'}
        if set(value) - allowed:
            raise ValueError('Extra Rig fields are forbidden; paths, commands, URLs and arguments are supervisor-owned')
        position = value.get('position', [0, 0])
        if not isinstance(position, list) or len(position) != 2 or any(type(n) is not int or not -150 <= n <= 150 for n in position):
            raise ValueError('Position must be two integer parcel coordinates between -150 and 150')
        duration = value.get('duration_seconds', 300)
        if type(duration) is not int or not 1 <= duration <= MAX_DURATION_SECONDS:
            raise ValueError('Client duration must be from 1 to 900 seconds')
        interaction = None
        if action in ('mcp', 'alttester'):
            method, arguments = value.get('method'), value.get('arguments', {})
            methods = MCP_TOOLS | {'tools/list'} if action == 'mcp' else ALT_ACTIONS
            if not isinstance(method, str) or method not in methods:
                raise ValueError('Only client interaction methods are allowed; host commands and reflection are excluded')
            if not isinstance(arguments, dict):
                raise ValueError('Client interaction arguments must be a JSON object')
            interaction = json.dumps({'method': method, 'arguments': arguments}, allow_nan=False)
            if len(interaction.encode()) > 32768:
                raise ValueError('Client interaction exceeds 32 KiB')
        return cls(host, action, *position, duration, interaction)

    def launch_arguments(self):
        if self.action != 'start':
            raise ValueError('Only start requests have launch arguments')
        return [
            '--realm', 'https://dcl.one', '--base-domain', BASE_DOMAIN,
            '--position', f'{self.x},{self.y}', '--mcp-port', '8123',
            '--skip-auth-screen', 'true', '--skip-version-check',
            # Unattended functional checks cannot acknowledge the hardware prompt.
            # The client still evaluates and records the actual hardware results.
            '--skip-minimum-specs-screen',
        ]


def validate_session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{32}', value):
        raise ValueError('Invalid supervisor-generated session identity')
    return value


def verify_owned_process(receipt, *, session_id, executable, process_id, started_at):
    """Never stop a process based only on a reusable PID or its image name."""
    validate_session_id(session_id)
    if not isinstance(receipt, dict):
        raise ValueError('Missing client ownership receipt')
    if type(process_id) is not int or process_id < 1:
        raise ValueError('Invalid client process identity')
    expected = {'session_id': session_id, 'executable': executable,
                'process_id': process_id, 'started_at': started_at}
    if not isinstance(started_at, str) or not started_at or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError('Client ownership changed; refusing to control this process')
    return True
