#!/usr/bin/env python3
"""警察の交通規制データ（JARTIC公開）から一方通行だけを取り出し、アプリ用の小さなファイルに分ける。

使い方:  python3 tools/build_oneway.py [--force]
出力:    data/oneway/index.json と data/oneway/{緯度番号}_{経度番号}.json（0.05度四方）
依存:    Python 3 標準ライブラリのみ
仕様:    https://www.jartic.or.jp/d/opendata/typeD_kisei_73_k_2.1.pdf

向きの確認: 座標の並び順が、県や警察署ごとまるごと逆になっているデータがある（2026年10月分の群馬・福岡・宮城など）。
そのまま使うと逆走を正しいと判定するため、tools/oneway_check.json の見本（OpenStreetMap で向きが確かな一方通行。
© OpenStreetMap contributors, ODbL）と突き合わせ、県・警察署の順に「そのまま」「逆に直す」「向きは不明」を決める。

各ファイルの中身は [線, 車種, 時間帯, 向き不明] の配列（後ろの既定値は省略）。
  線     通れる向きの順に並べた折れ線（Encoded Polyline・小数5桁）
  車種   規制の対象。1=原付 2=51〜125cc 4=126cc以上 の合計（全車種なら省略）
  時間帯 [[開始, 終了], ...]（HHMM。終日なら省略か 0）
  向き不明 1 なら、一方通行だが進める向きがあてにならない道
"""
import csv, io, json, math, os, shutil, sys, tempfile, time, urllib.request, zipfile

CHECK = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'oneway_check.json')
BASE = 'https://www.jartic.or.jp/d/opendata'
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data', 'oneway')
STEP = 20          # 1度を20等分 = 0.05度
csv.field_size_limit(10 ** 9)


def fetch(url, path=None):
    for i in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'nirin-navi-builder'}), timeout=120) as r:
                if path is None:
                    return r.read()
                with open(path, 'wb') as f:
                    shutil.copyfileobj(r, f)
                return None
        except OSError:
            if i == 3:
                raise
            time.sleep(5 * (i + 1))


def rows(path):
    """zip の中の CSV から、一方通行（共通規制種別コード 11）の行を {項目名: 値} で返す"""
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if not name.lower().endswith('.csv'):
                continue
            with io.TextIOWrapper(z.open(name), encoding='cp932', errors='replace', newline='') as f:
                r = csv.reader(f)
                head = next(r)
                k = head.index('共通規制種別コード')
                for x in r:
                    if len(x) > k and x[k].strip() in ('11', '011'):
                        yield dict(zip(head, x))


def bits(code):
    """'1000000100' のような対象コードを、立っている位置（右から1, 2, …）の集合にする"""
    c = code.strip()
    return {i + 1 for i, v in enumerate(reversed(c)) if v == '1'} if c and set(c) <= {'0', '1'} else set()


def vehicles(row):
    """規制がかかる二輪の区分。読み取れないものは「かかる」とみなす（安全側）"""
    codes = {n: [row.get('対象車両コード%d_%s' % (n, c), '').strip() for c in 'ABCD'] for n in range(1, 6)}
    slots = [n for n in codes if any(x.strip('0') for x in codes[n])]
    mask = 0 if slots and all(set(x) <= {'0', '1'} for n in slots for x in codes[n]) else 7
    for n in slots:
        a, b, c, d = (bits(row.get('対象車両コード%d_%s' % (n, x), '')) for x in 'ABCD')
        if 1 in a or 1 in d or 15 in d or 15 in a:        # 車両・二輪・その他
            mask |= 7
        if 2 in a or 2 in d:                               # 自動車・自二輪
            mask |= 6
        if 4 in d:
            mask |= 1                                      # 原付
        if 5 in d:
            mask |= 2                                      # 小二輪
    for n in range(1, 6):
        if row.get('除外時間%d_開始' % n, '').strip() not in ('', '0', '0000') or row.get('除外曜日コード%d' % n, '').strip():
            continue                                       # 時間・曜日つきの除外は使わない（安全側）
        d = bits(row.get('除外車両コード%d_D' % n, ''))
        if 1 in d:
            mask = 0
        if 2 in d:
            mask &= ~6
        if 4 in d:
            mask &= ~1
        if 5 in d:
            mask &= ~2
    return mask


def hours(row):
    """[[開始, 終了], ...]。終日なら空。曜日と期間は見ない（いつでも対象とみなす・安全側）"""
    out = []
    for n in range(1, 6):
        s, e = row.get('規制時間%d_開始' % n, '').strip(), row.get('規制時間%d_終了' % n, '').strip()
        if not s and not e:
            continue
        try:
            s, e = int(s or 0), int(e or 2400)
        except ValueError:
            return []
        if (s, e) in ((0, 0), (0, 2400), (0, 2359)) or s == e or not (0 <= s <= 2400 and 0 <= e <= 2400):
            return []
        out.append([s, e])
    return out


def line(row):
    pts = []
    for q in row['規制場所の経度緯度'].split(';'):
        a = q.split()
        if len(a) != 2:
            continue
        try:
            x, y = float(a[0]), float(a[1])
        except ValueError:
            continue
        if 122 < x < 154 and 20 < y < 46 and (not pts or pts[-1] != (y, x)):
            pts.append((y, x))
    # 1（禁止）は「進入禁止の標識 → 入口」の順。通れる向きにするため逆にする。2（指定）は通れる向きのまま
    code = row.get('指定・禁止方向の別コード', '').strip()
    return pts[::-1] if code == '1' else pts if code == '2' else []


def dist(p, a, b):
    kx = 111320 * math.cos(math.radians(p[0])); ky = 110540
    ax, ay, dx, dy = (a[1] - p[1]) * kx, (a[0] - p[0]) * ky, (b[1] - a[1]) * kx, (b[0] - a[0]) * ky
    l2 = dx * dx + dy * dy
    t = max(0, min(1, -(ax * dx + ay * dy) / l2)) if l2 else 0
    return math.hypot(ax + t * dx, ay + t * dy)


def simplify(p, tol=1.5):
    keep, stack = {0, len(p) - 1}, [(0, len(p) - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        k = max(range(i + 1, j), key=lambda n: dist(p[n], p[i], p[j]))
        if dist(p[k], p[i], p[j]) > tol:
            keep.add(k); stack += [(i, k), (k, j)]
    return [p[i] for i in sorted(keep)]


def encode(p):
    out, py, px = [], 0, 0
    for y, x in p:
        y, x = round(y * 1e5), round(x * 1e5)
        for v in (y - py, x - px):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 32:
                out.append(chr((32 | (v & 31)) + 63)); v >>= 5
            out.append(chr(v + 63))
        py, px = y, x
    return ''.join(out)


def tiles_of(p):
    s = set()
    for a, b in zip(p, p[1:]):
        n = max(1, int(max(abs(a[0] - b[0]), abs(a[1] - b[1])) / 0.002))
        for k in range(n + 1):
            s.add((math.floor((a[0] + (b[0] - a[0]) * k / n) * STEP), math.floor((a[1] + (b[1] - a[1]) * k / n) * STEP)))
    return s


def votes(refs, items):
    """見本 [緯度, 経度, 進める方位] ごとに、いちばん近い線と比べる → [(警察署, 一致なら True), ...]。items は [(警察署, 線), ...]"""
    out, grid = [], {}
    for st, p in items:
        for a, b in zip(p, p[1:]):
            n = max(1, int(max(abs(a[0] - b[0]), abs(a[1] - b[1])) / 0.0005) + 1)
            for c in {(int((a[0] + (b[0] - a[0]) * k / n) * 1000), int((a[1] + (b[1] - a[1]) * k / n) * 1000)) for k in range(n + 1)}:
                grid.setdefault(c, []).append((a, b, st))
    for y, x, deg in refs:
        kx, ky = 111320 * math.cos(math.radians(y)), 110540
        ux, uy = math.sin(math.radians(deg)), math.cos(math.radians(deg))
        best = (6, None, None)
        for cy in (-1, 0, 1):
            for cx in (-1, 0, 1):
                for a, b, st in grid.get((int(y * 1000) + cy, int(x * 1000) + cx), ()):
                    dx, dy = (b[1] - a[1]) * kx, (b[0] - a[0]) * ky
                    n = math.hypot(dx, dy)
                    if n < 1 or abs(dx * ux + dy * uy) / n < 0.9:
                        continue
                    d = dist((y, x), a, b)
                    if d < best[0]:
                        best = (d, st, dx * ux + dy * uy > 0)
        if best[1] is not None:
            out.append(best[1:])
    return out


def judge(v):
    """見本との比較から 1=そのまま -1=逆に直す 0=はっきりしない"""
    ok = sum(1 for _, x in v if x)
    return 0 if len(v) < 8 else 1 if ok >= 0.9 * len(v) else -1 if ok <= 0.1 * len(v) else 0


class Builder:
    def __init__(self):
        self.tiles, self.counts, self.skipped, self.seen, self.notes, self.unsure = {}, {}, {}, set(), {}, 0
        with open(CHECK, encoding='utf-8') as f:
            self.refs = json.load(f)

    def add_pref(self, pref, rows):
        """1県分を、向きを確かめてから加える"""
        items = [(r.get('警察署コード', ''), line(r), r) for r in rows]
        v = votes(self.refs.get(pref, []), [x[:2] for x in items if len(x[1]) > 1])
        if len(v) < 8:
            sys.exit('%s の向きを確かめる見本が足りないため中止しました（%d か所）' % (pref, len(v)))
        whole = judge(v)
        by = {st: judge([x for x in v if x[0] == st]) for st in sorted({x[0] for x in items})} if not whole else {}
        for st, _, r in items:
            self.add(pref, r, whole or by[st])
        ok = sum(1 for _, x in v if x)
        self.notes[pref] = [ok, len(v) - ok, whole] + ([{k: n for k, n in by.items() if n}] if by else [])

    def skip(self, why):
        self.skipped[why] = self.skipped.get(why, 0) + 1

    def add(self, pref, row, way):
        if row.get('意思決定廃止日', '').strip():
            return self.skip('廃止')
        p, v, h = line(row), vehicles(row), hours(row)
        if way < 0:
            p = p[::-1]
        if len(p) < 2:
            return self.skip('位置か向きが不明')
        if not v:
            return self.skip('二輪は対象外')
        if max(math.dist(a, b) for a, b in zip(p, p[1:])) > 0.03:
            return self.skip('点の間が離れすぎ')
        rec = [encode(simplify(p))]
        if v != 7 or h or not way:
            rec.append(v)
        if h or not way:
            rec.append(h or 0)
        if not way:
            rec.append(1)
            self.unsure += 1
        key = json.dumps(rec)
        if key in self.seen:
            return self.skip('重複')
        self.seen.add(key)
        self.counts[pref] = self.counts.get(pref, 0) + 1
        for t in tiles_of(p):
            self.tiles.setdefault(t, []).append(rec)

    def write(self, month, released):
        old = {}
        try:
            with open(os.path.join(OUT, 'index.json'), encoding='utf-8') as f:
                old = json.load(f)
        except OSError:
            pass
        # 取り違えや欠けのあるデータで上書きしないための確認
        total, before = sum(self.counts.values()), sum(old.get('counts', {}).values())
        if len(self.counts) < 47 or total < 90000 or total < before * 0.95:
            sys.exit('件数が少なすぎるため中止しました: %d県 %d件（前回 %d件）' % (len(self.counts), total, before))
        for k, n in old.get('counts', {}).items():
            if self.counts.get(k, 0) < n * 0.7:
                sys.exit('%s の件数が大きく減ったため中止しました: %d → %d' % (k, n, self.counts.get(k, 0)))
        shutil.rmtree(OUT, ignore_errors=True)
        os.makedirs(OUT)
        for (y, x), recs in self.tiles.items():
            with open(os.path.join(OUT, '%d_%d.json' % (y, x)), 'w', encoding='utf-8') as f:
                json.dump(sorted(recs, key=json.dumps), f, separators=(',', ':'))
        with open(os.path.join(OUT, 'index.json'), 'w', encoding='utf-8') as f:
            json.dump({'month': month, 'released': released, 'step': STEP,
                       'source': '「交通規制情報」（公益財団法人日本道路交通情報センター） https://www.jartic.or.jp/service/opendata/ を加工して作成',
                       'counts': self.counts, 'direction': self.notes, 'tiles': sorted('%d_%d' % t for t in self.tiles)}, f, ensure_ascii=False, separators=(',', ':'))
        print('%s: %d件 %dファイル / 除いたもの %s / 向き不明 %d件' % (month, total, len(self.tiles), self.skipped, self.unsure))


def main():
    cat = next(c for c in json.loads(fetch(BASE + '/opendata.json')) if c['type'] == 'typeD')
    try:
        with open(os.path.join(OUT, 'index.json'), encoding='utf-8') as f:
            if json.load(f)['released'] == cat['releaseDay'] and '--force' not in sys.argv:
                print('新しいデータはありません（%s）' % cat['targetMonth'])
                return
    except (OSError, KeyError):
        pass
    b = Builder()
    with tempfile.TemporaryDirectory() as d:
        for t in cat['targetList']:
            pref, path = t['link'].split('typeD_')[1][:-4], os.path.join(d, 'x.zip')
            fetch(BASE + t['link'], path)
            b.add_pref(pref, rows(path))
            print(pref, b.counts.get(pref, 0), '向き', b.notes[pref], flush=True)
            time.sleep(1)
    b.write(cat['targetMonth'], cat['releaseDay'])


if __name__ == '__main__':
    main()
