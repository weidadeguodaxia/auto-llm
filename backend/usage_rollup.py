"""Exact hourly aggregates; partial hours and free-text searches use retained details."""
from __future__ import annotations

import math
import re

DIMENSIONS = ('key_id', 'key_name', 'requested_model', 'endpoint', 'request_type', 'status', 'outcome')
NUMBERS = ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cached_tokens', 'cost_usd', 'ttft_ms', 'duration_ms')
EXPRESSIONS = {
    'total': '1',
    'errors': "CASE WHEN status < 200 OR status >= 300 OR outcome != 'completed' THEN 1 ELSE 0 END",
    'errors_4xx': 'CASE WHEN status >= 400 AND status < 500 THEN 1 ELSE 0 END',
    'errors_5xx': 'CASE WHEN status >= 500 THEN 1 ELSE 0 END',
    **{f'status_{status}': f'CASE WHEN status={status} THEN 1 ELSE 0 END' for status in (401, 429, 499)},
    'unpriced': 'cost_usd IS NULL',
    'unknown_usage': 'input_tokens IS NULL OR output_tokens IS NULL',
}
for name in NUMBERS:
    EXPRESSIONS[name+'_sum'] = f'coalesce({name},0)'
    EXPRESSIONS[name+'_n'] = f'{name} IS NOT NULL'
METRICS = tuple(EXPRESSIONS)
DIM_SELECT = ','.join(f'coalesce({name},{-1 if name == "status" else chr(39)+chr(39)})' for name in DIMENSIONS)
METRIC_SELECT = ','.join(f'coalesce(sum({expression}),0)' for expression in EXPRESSIONS.values())
KEYS = ('hour', *DIMENSIONS)
INSERT = 'INSERT INTO usage_hourly ('+','.join((*KEYS, *METRICS))+') '
UPSERT = (' ON CONFLICT('+','.join(KEYS)+') DO UPDATE SET '+
          ','.join(f'{name}=usage_hourly.{name}+excluded.{name}' for name in METRICS))


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS usage_aggregate_state (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)')
    version = db.execute('SELECT version FROM usage_aggregate_state WHERE id=1').fetchone()
    db.execute('CREATE TABLE IF NOT EXISTS usage_hourly (hour INTEGER NOT NULL,'+
               ','.join(name+(' INTEGER' if name == 'status' else ' TEXT')+' NOT NULL' for name in DIMENSIONS)+','+
               ','.join(name+' REAL NOT NULL' if name in ('cost_usd_sum','ttft_ms_sum','duration_ms_sum') else name+' INTEGER NOT NULL' for name in METRICS)+
               ',PRIMARY KEY('+','.join(KEYS)+')) WITHOUT ROWID')
    if version is None:
        rebuild(db)
        db.execute('INSERT INTO usage_aggregate_state VALUES (1,1)')
    elif version[0] != 1:
        raise ValueError('unsupported_usage_aggregate_version')


def rebuild(db, hours=None):
    if hours is None:
        db.execute('DELETE FROM usage_hourly')
        predicate, args = '', []
    else:
        if not hours:
            return
        placeholders = ','.join('?' for _ in hours)
        db.execute(f'DELETE FROM usage_hourly WHERE hour IN ({placeholders})', list(hours))
        predicate = ' WHERE '+ ' OR '.join('(created_at >= ? AND created_at < ?)' for _ in hours)
        args = [value for hour in hours for value in (hour*3600,(hour+1)*3600)]
    db.execute(INSERT+'SELECT CAST(created_at/3600 AS INTEGER),'+DIM_SELECT+','+METRIC_SELECT+
               ' FROM requests'+predicate+' GROUP BY CAST(created_at/3600 AS INTEGER),'+DIM_SELECT, args)


def record(db, identifier):
    # Aggregate exactly the row committed to the detail table, in the same transaction.
    db.execute(INSERT+'SELECT CAST(created_at/3600 AS INTEGER),'+DIM_SELECT+','+
               ','.join(EXPRESSIONS.values())+' FROM requests WHERE id=?'+UPSERT, (identifier,))


def stats(db, start, end, filters, args, *, search=False):
    totals = dict.fromkeys(METRICS, 0)
    def add(table, predicate, parameters, aggregate=False):
        selections = ','.join(f'coalesce(sum({name if aggregate else expression}),0) AS {name}'
                              for name, expression in EXPRESSIONS.items())
        effective_filters = filters
        if aggregate:
            effective_filters = re.sub(r"\bstatus\b", "nullif(status,-1)", effective_filters)
            effective_filters = re.sub(r"\boutcome\b", "nullif(outcome,'')", effective_filters)
        row = db.execute(f'SELECT {selections} FROM {table} WHERE {predicate}'+effective_filters, parameters+args).fetchone()
        for name in METRICS:
            totals[name] += row[name]
    first, after_last = math.ceil(start/3600), math.floor(end/3600)
    if search or first >= after_last:
        add('requests', 'created_at >= ? AND created_at <= ?', [start,end])
    else:
        add('usage_hourly', 'hour >= ? AND hour < ?', [first,after_last], True)
        if start < first*3600:
            add('requests', 'created_at >= ? AND created_at < ?', [start,first*3600])
        add('requests', 'created_at >= ? AND created_at <= ?', [after_last*3600,end])
    result = {name: totals[name] for name in ('total','errors','errors_4xx','errors_5xx','status_401','status_429','status_499','unpriced','unknown_usage')}
    for name in NUMBERS:
        value = totals[name+'_sum'] if totals[name+'_n'] else None
        if name in ('ttft_ms','duration_ms'):
            result['avg_'+name] = value/totals[name+'_n'] if value is not None else None
        else:
            result[name] = value
    return result


def options(db, start, end):
    first, after_last = math.ceil(start/3600), math.floor(end/3600)
    if first >= after_last:
        source = 'SELECT '+','.join(DIMENSIONS)+' FROM requests WHERE created_at >= ? AND created_at <= ?'
        args = [start,end]
    else:
        source = ('SELECT '+','.join(DIMENSIONS)+' FROM usage_hourly WHERE hour >= ? AND hour < ? UNION ALL '
                  'SELECT '+','.join(DIMENSIONS)+' FROM requests WHERE (created_at >= ? AND created_at < ?) '
                  'OR (created_at >= ? AND created_at <= ?)')
        args = [first,after_last,start,first*3600,after_last*3600,end]
    result = {}
    for col in ('requested_model','endpoint','request_type'):
        result[col] = [row[0] for row in db.execute(f"SELECT DISTINCT {col} FROM ({source}) WHERE {col} IS NOT NULL AND {col} != '' ORDER BY {col}", args)]
    result['keys'] = [dict(row) for row in db.execute(f'SELECT key_id,key_name FROM ({source}) GROUP BY key_id,key_name ORDER BY key_name',args)]
    return result
