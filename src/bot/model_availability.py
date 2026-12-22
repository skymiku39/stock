"""Cross-process model circuit with a single real-call recovery trial."""
from __future__ import annotations

import os
from pathlib import Path
import time

from bot.runtime_state import FileLock, atomic_json, read_json


def error_kind(error):
    value = str(error).lower()
    # 拒答是針對這一則輸入的結果，服務本身正常；不能當成提供者故障把所有模型工作擋掉。
    if value.startswith('refusal'):
        return 'content'
    # 餘額或帳單不足（claude_client 以 billing: 開頭標示）：和限流、過載、金鑰無效分開。
    if value.startswith('billing'):
        return 'billing'
    if any(s in value for s in ('usage limit', 'quota', 'rate limit', 'rate_limit', 'credits depleted')):
        return 'quota'
    if any(s in value for s in ('unauthorized', 'authentication', 'not logged', 'token expired', '401')):
        return 'authentication'
    return 'provider'


# 餘額／帳單問題的熔斷時間。健康檢查不計費、看不到餘額，提早探測只會「恢復 → 研究啟動 → 立刻失敗 → 再熔斷」，
# 所以這一類等滿這段時間才再試（model_recovery 不做提早探測）。其他類別仍是 30 分鐘。
BILLING_BLOCK_SECONDS = 3600
BILLING_REASON = '餘額或帳單問題，需要人工處理'


class ModelAvailability:
    def __init__(self, root, client):
        self.root, self.client = Path(root), client
        self.path = self.root / 'data/llm_availability.json'
        self.lock = FileLock(self.root / 'data/.llm-call.lock')
        self.key = f'{client.url}|{client.model}|{client.effort}'

    def deferred(self, reason, retry_at, kind='unavailable'):
        return '', {'error': reason, 'error_kind': kind, 'deferred': True, 'next_retry_at': retry_at}

    # -- Message Batches（bot.claude_batch）不經過 generate：另外讀寫同一份熔斷狀態 ------------
    def current_block(self):
        """熔斷中就回 (原因, 重試時間, 類別)，否則 None。只讀檔，不做健康檢查、不呼叫 API。"""
        state = read_json(self.path)
        if state.get('configuration') != self.key:
            return None
        if state.get('status') == 'blocked' and state.get('next_retry_at', 0) > time.time():
            return state.get('reason', 'model paused'), state['next_retry_at'], state.get('error_kind', 'unavailable')
        return None

    def record_failure(self, error):
        """批次的 API 呼叫失敗（建立、查詢、取回）時，照 generate 的規則熔斷；回傳 (原因, 重試時間, 類別)。

        拒答（content）不會出現在這裡。額度問題不做健康檢查（不呼叫 API），一律等 30 分鐘。
        """
        error = str(error)
        kind = error_kind(error)
        retry = time.time() + 1800
        if kind == 'billing':
            retry = time.time() + BILLING_BLOCK_SECONDS
            error = f'{BILLING_REASON}：{error}'
        if not self.lock.acquire():
            return error, retry, kind
        try:
            state = read_json(self.path)
            if state.get('configuration') != self.key:
                state = {}
            state.update(configuration=self.key, status='blocked', error_kind=kind, reason=error,
                         next_retry_at=retry, checked_at=time.time())
            state.pop('lease_until', None)
            atomic_json(self.path, state)
        finally:
            self.lock.release()
        return error, retry, kind

    def generate(self, prompt):
        if not self.lock.acquire():
            return self.deferred('another model call is active', time.time() + 60, 'busy')
        try:
            now = time.time()
            state = read_json(self.path)
            if state.get('configuration') != self.key:
                state = {}
            if state.get('status') == 'probing' and state.get('lease_until', 0) > now:
                return self.deferred('previous model call recovery lease has not expired', state['lease_until'], 'busy')
            if state.get('status') == 'blocked' and state.get('next_retry_at', 0) > now:
                return self.deferred(state.get('reason', 'model paused'), state['next_retry_at'], state.get('error_kind', 'unavailable'))
            if state.get('status') != 'available' or now - state.get('checked_at', 0) >= 1800:
                health = self.client.health(timeout=10)
                state.update(configuration=self.key, checked_at=now, health=health)
                if not health.get('available'):
                    reason = ('model quota unavailable' if health.get('quota_blocked') else
                              'model authentication unavailable' if not health.get('authenticated') else
                              'model service/configuration/limits not verified')
                    retry = health.get('next_retry_epoch', now + 1800)
                    state.update(status='blocked', reason=reason, error_kind='quota' if health.get('quota_blocked') else 'unavailable', next_retry_at=retry)
                    atomic_json(self.path, state)
                    return self.deferred(reason, retry, state['error_kind'])
            state.update(configuration=self.key, status='probing', lease_until=now + self.client.timeout + 60, owner_pid=os.getpid())
            atomic_json(self.path, state)
            try:
                text, info = self.client.generate(prompt)
            except Exception as exc:
                text, info = '', {'error': str(exc)}
            info = dict(info)
            if not isinstance(text, str) or not text.strip() or info.get('error'):
                error = str(info.get('error') or 'model returned no usable output')
                kind = error_kind(error)
                retry = time.time() + 1800
                if kind == 'content':
                    # 模型有回應，只是拒答這一則；不熔斷，讓呼叫端自己處理這一筆。
                    state.update(status='available', reason='', error_kind='', next_retry_at=0)
                    info.update(error=error, error_kind=kind)
                    state.pop('lease_until', None)
                    atomic_json(self.path, state)
                    return text, info
                if kind == 'quota':
                    health = self.client.health(timeout=10)
                    retry = health.get('next_retry_epoch', retry)
                    state['health'] = health
                if kind == 'billing':
                    retry = time.time() + BILLING_BLOCK_SECONDS
                    error = f'{BILLING_REASON}：{error}'
                state.update(status='blocked', error_kind=kind, reason=error, next_retry_at=retry)
                info.update(error=error, error_kind=kind, next_retry_at=retry)
            else:
                state.update(status='available', reason='', error_kind='', next_retry_at=0, last_success_at=time.time())
            state.pop('lease_until', None)
            atomic_json(self.path, state)
            return text, info
        finally:
            self.lock.release()
