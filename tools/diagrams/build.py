#!/usr/bin/env python3
"""Build portfolio diagrams with the installed caru-ini/stack-diagram skill.

Usage: python3 tools/diagrams/build.py --icons /tmp/portfolio-stack-icons [--render]
The skill's template, icon fetcher and HTML builder remain the source of truth.
"""
import argparse
import html
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def edge_path(a, b, index):
    x1, y1 = a['x'], a['y']
    x2, y2 = b['x'], b['y']
    if y1 == y2 and abs(a['col'] - b['col']) == 1:
        sign = 1 if x2 > x1 else -1
        return f'M{x1+sign*36} {y1+30} H{x2-sign*36}', (x1+x2)/2, y1+21
    if y1 == y2:
        band = y1 - 20 - (index % 2) * 12
        return f'M{x1} {y1-5} V{band} H{x2} V{y2-5}', (x1+x2)/2, band-8
    if abs(a['row'] - b['row']) == 1:
        if y2 > y1:
            band = y2 - 10
            return f'M{x1} {y1+118} V{band} H{x2} V{y2-5}', (x1+x2)/2, band-8
        band = y1 - 10
        return f'M{x1} {y1-5} V{band} H{x2} V{y2+118}', (x1+x2)/2, band-8
    # Multi-row links use an empty corridor beside the source column.
    corridor = x1 - 115
    band = y2 + 30
    return f'M{x1-36} {y1+30} H{corridor} V{band} H{x2-36}', corridor+8, (y1+y2)/2+20


def draft(spec, template, manifest):
    positions = {(n['col'], n['row']) for n in spec['nodes']}
    if len(positions) != len(spec['nodes']):
        raise ValueError(f"Duplicate node position: {spec['slug']}")
    nodes = {n['id']: dict(n, x=125+n['col']*250, y=110+n['row']*240) for n in spec['nodes']}
    width = (max(n['col'] for n in nodes.values())+1)*250
    height = (max(n['row'] for n in nodes.values())+1)*240+70
    groups = []
    for g in spec['groups']:
        selected = [nodes[i] for i in g['nodes']]
        left = min(n['x'] for n in selected)-110
        top = min(n['y'] for n in selected)-60
        right = max(n['x'] for n in selected)+110
        bottom = max(n['y'] for n in selected)+150
        logo = '<img class="plate" src="%%ICON_gcp%%" alt="">' if g['kind']=='gcp' else ''
        groups.append(f'<div class="group {g["kind"]}" style="left:{left}px;top:{top}px;width:{right-left}px;height:{bottom-top}px"><div class="g-label">{logo}{html.escape(g["name"])}</div></div>')
    paths = []
    for i, e in enumerate(spec['edges']):
        path, lx, ly = edge_path(nodes[e['from']], nodes[e['to']], i)
        lx, ly = e.get("label_x", lx), e.get("label_y", ly)
        paths.append(f'<path class="{e["kind"]}" data-from="{e["from"]}" data-to="{e["to"]}" d="{path}" marker-end="url(#ar)"/>')
        if e['label']:
            paths.append(f'<text class="el {"a" if e["kind"]=="e" else ""}" x="{lx}" y="{ly}" text-anchor="middle">{html.escape(e["label"])}</text>')
    node_markup=[]
    for n in nodes.values():
        node_markup.append(f'<div class="node" id="{n["id"]}" style="left:{n["x"]-90}px;top:{n["y"]}px;width:180px"><div class="tile"><img src="%%ICON_{n["icon"]}%%" alt="{html.escape(n["name"], quote=True)}"></div><div class="name"><span>{html.escape(n["name"])}</span></div><div class="role"><span>{html.escape(n["role"])}</span></div></div>')
    defs = '<defs><marker id="ar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="context-stroke"/></marker></defs>'
    content = '\n'.join(groups)+f'<svg class="edges" viewBox="0 0 {width} {height}" aria-hidden="true">'+defs+'\n'.join(paths)+'</svg>'+ '\n'.join(node_markup)
    # Keep the skill's theme, fonts, node treatment and SVG edge layer.
    start = template.index('    <!-- GROUPS')
    end = template.index('\n  </div>\n  </div>', start)
    doc = template[:start]+content+template[end:]
    doc = doc.replace('width: 1000px; height: 540px',f'width: {width}px; height: {height}px')
    doc = doc.replace('width:1000px; height:540px',f'width:{width}px; height:{height}px')
    doc = doc.replace('<!-- TITLE -->',html.escape(spec['title']))
    doc = doc.replace('<!-- KICKER: e.g. stack-diagram / author / 2026-08 -->','DATA PLATFORM PORTFOLIO')
    doc = doc.replace('<!-- LEDE: 1-2 short sentences, or delete this <p> -->',html.escape(spec.get('note','') or 'Generalized architecture. No company resource identifiers.'))
    doc = doc.replace('<!-- FOOT-LEFT: author / one-liner -->','Example identifiers only. Logos belong to their respective owners.')
    used={n['icon'] for n in nodes.values()}
    if any(g['kind']=='gcp' for g in spec['groups']): used.add('gcp')
    names={'gcp':'Google Cloud product icons','k8s':'Kubernetes Community Icons','cncf':'CNCF Artwork','lucide':'Lucide','svgl':'svgl','devicon':'devicon','gilbarbara':'gilbarbara/logos'}
    sources=sorted({names.get(manifest[k]['source'],manifest[k]['source']) for k in used})
    doc=re.sub(r'<!-- FOOT-RIGHT:.*?-->', 'icons: '+html.escape(' / '.join(sources)),doc)
    doc=doc.replace(' · made with', ', made with')
    doc=doc.replace('request path','data / request flow').replace('internal</span>','secondary flow</span>')
    return doc


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--icons',type=Path,required=True)
    parser.add_argument('--skill-root',type=Path,default=Path.home()/'.codex/skills/stack-diagram')
    parser.add_argument('--render',action='store_true')
    parser.add_argument('--fetch',action='store_true',help='Fetch official icons into the external cache directory')
    parser.add_argument('--only',help='diagram slug')
    args=parser.parse_args()
    if args.fetch:
        icons=json.loads((Path(__file__).parent/'icons.json').read_text())
        args.icons.mkdir(parents=True,exist_ok=True)
        subprocess.run([sys.executable,str(args.skill_root/'scripts/fetch_icons.py'),str(args.icons),*[f'{name}:{slug}' for name,slug in icons.items()]],check=True)
    specs=json.loads((Path(__file__).parent/'specs.json').read_text())
    manifest=json.loads((args.icons/'manifest.json').read_text())
    template=(args.skill_root/'assets/template.html').read_text()
    output=ROOT/'assets/diagrams'; output.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='portfolio-diagrams-') as temp:
        for spec in specs:
            if args.only and spec['slug']!=args.only: continue
            path=Path(temp)/(spec['slug']+'.html')
            path.write_text(draft(spec,template,manifest))
            dest=output/path.name
            subprocess.run([sys.executable,str(args.skill_root/'scripts/build.py'),str(path),str(args.icons),str(dest),'--fonts',str(args.skill_root/'assets/fonts')],check=True)
            if args.render:
                subprocess.run([sys.executable,str(args.skill_root/'scripts/render_png.py'),str(dest),str(dest.with_suffix('.png')),'--scale','2'],check=True)
            print(spec['slug'])

if __name__=='__main__': main()
