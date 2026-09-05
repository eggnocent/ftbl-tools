"""Replayable upstream O/U transforms; consume frozen inputs, never invert final lambdas."""
from copy import deepcopy


def opponent_adjusted_lambdas(home, away, reference):
    def raw(stats, key):
        return float(next((v for v in (stats.get(key), stats.get('xg_per_match'), 1.3) if v is not None)))
    rh, ra = raw(home, 'xg_home_pm'), raw(away, 'xg_away_pm')
    def adjusted(value, conceded, average):
        blend = .65 * (value * (conceded / average)) + (1-.65) * value
        return round(max(.3, min(4.5, max(value*.8, min(value*1.2, blend)))), 3)
    return (adjusted(rh, away['xga_away_pm'], reference['away']),
            adjusted(ra, home['xga_home_pm'], reference['home']))


def without_venue_blend(home, away):
    stats = [deepcopy(home), deepcopy(away)]
    if any(not s.get('_ou_pre_venue') for s in stats):
        raise ValueError('pre_venue_inputs')
    if not any(s['_ou_pre_venue']['blend'] for s in stats):
        return stats
    for item in stats:
        cap = item['_ou_pre_venue']
        for key, after in cap['after'].items():
            if item.get(key) != after:
                raise ValueError(f'{key}_intervening_transform')
        item.update(cap['before'])
    if any(s.get('adj_lambda') is not None for s in stats):
        reference = stats[0].get('_ou_opponent_reference')
        if not reference:
            raise ValueError('pre_venue_opponent_adjustment_transform')
        adjusted = opponent_adjusted_lambdas(*stats, reference)
        for i, (side, item) in enumerate(zip(('home', 'away'), stats)):
            value = adjusted[i]
            if item.get('_ou_adj_skip_raw'):
                value = float(next(v for v in (item.get(f'xg_{side}_pm'), item.get('xg_per_match'), 1.3) if v is not None))
            for factor in item.get('_ou_adj_factors', []):
                value = round(max(.3, min(4.5, value * factor)), 3)
            item['adj_lambda'] = value
            if item.get('_xga_upstream_lambda'):
                item['_xga_upstream_lambda']['xga_upstream_value'] = item.get(f'xga_{side}_pm')
    return stats
