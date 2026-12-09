"""An inline SVG line chart, plus the small script that makes it zoomable.

The other operator pages are deliberately JavaScript-free: they are read once,
by a person, possibly while pasting numbers into an email. A graph is different
-- "how fast is this growing?" is a question you answer by looking *and*
narrowing, and narrowing needs interaction.

So the compromise is explicit and narrow:

* the chart is a **server-rendered SVG**. With scripting off you get the full
  range, drawn correctly. Nothing below the fold depends on the script.
* the script is **inline, ~2 KB, no dependencies**. It re-projects the same
  points for a drag-selected or wheel-zoomed window and redraws three groups
  inside the existing SVG. It never fetches, and it does not run unless the SVG
  and its data block are both present.

What that costs: after the first interaction the geometry is drawn by the
browser rather than by this module, so the two must agree. They share a scale
(linear in time, linear in value, identical padding) and the tests pin the
server-rendered output; the script is kept deliberately dumb to limit the ways
they can diverge.

The numbers, the axis labels and the units all come from here. The script only
moves them.
"""

from __future__ import annotations

import html
import json
import math
from datetime import datetime

# Every attribute in the emitted SVG is quoted. Unquoted values are legal HTML
# but `<polygon class=area/>` parses as class="area/" -- the `/` is part of the
# value, not a self-closing mark -- and the stylesheet silently matches nothing.
WIDTH = 760
HEIGHT = 280
PAD = {"left": 62, "right": 14, "top": 12, "bottom": 28}

# Axis labels are short: the chart sits in a 52rem column and a long tick would
# push the plot area left.
_TICK_FORMATS = (
    ("%d %b %H:%M", 2 * 86400),   # under two days on screen: hours matter
    ("%d %b", 400 * 86400),       # under a year: no year needed
    ("%b %Y", None),              # longer: month granularity
)


def _when(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp)


def _label_style(span_seconds: float) -> str:
    for fmt, limit in _TICK_FORMATS:
        if limit is None or span_seconds < limit:
            return fmt
    return "%b %Y"


def _nice_ticks(low: float, high: float, count: int = 4) -> list[float]:
    """Round tick positions covering ``low``..``high``.

    Chosen so labels are readable numbers (1, 2, 5 × 10ⁿ) rather than whatever
    the data happens to span, which is what makes a growth chart readable when
    the growth is a few percent.
    """
    if high <= low:
        high = low + 1
    raw = (high - low) / max(1, count)
    # Order of magnitude of the step. Derived with log10 rather than from the
    # digit count of `raw`: the integer trick gives 1 for anything below ten,
    # so a flat series whose step is 0.5 got a 0.001 step and 216 grid lines.
    magnitude = 10 ** math.floor(math.log10(abs(raw))) if raw else 1
    step = magnitude
    for factor in (1, 2, 2.5, 3, 5, 10):
        step = magnitude * factor
        if step >= raw:
            break
    start = (int(low / step)) * step
    ticks = []
    value = start
    while value <= high + step * 0.001:
        if value >= low - step * 0.001:
            ticks.append(round(value, 6))
        value += step
    return ticks


def _mi_b(size: int) -> float:
    """MiB, printed as MB to match `pg_size_pretty`, which the page also uses."""
    return size / (1024 * 1024)


def render(points: list[dict], unit: str = "MB", value_key: str = "size_bytes",
           title: str = "Database size") -> str:
    """Return the chart: an SVG, a JSON data block, and the zoom script.

    ``points`` is a list of ``{"sampled_at": iso, "size_bytes": n, ...}``. One
    point is enough to draw -- it renders as a dot with a note, because a line
    needs two and pretending otherwise yields an empty box that looks broken.
    """
    esc = html.escape
    if not points:
        return ('<p class=empty>No samples yet. The worker records one every '
                'few minutes; the graph appears after the first.</p>')

    times = [_when(p["sampled_at"]) for p in points]
    values = [_mi_b(p[value_key]) if value_key == "size_bytes" else float(p[value_key])
              for p in points]
    first, last = times[0], times[-1]
    span = (last - first).total_seconds() or 1.0

    plot_w = WIDTH - PAD["left"] - PAD["right"]
    plot_h = HEIGHT - PAD["top"] - PAD["bottom"]

    # A flat series has no vertical range to scale against; give it one so the
    # line sits in the middle rather than on the floor.
    low, high = min(values), max(values)
    if high - low < 1e-9:
        low, high = low - 1, low + 1
    headroom = (high - low) * 0.08
    low -= headroom
    high += headroom
    ticks = _nice_ticks(low, high)

    def x(when: datetime) -> float:
        return PAD["left"] + (when - first).total_seconds() / span * plot_w

    def y(value: float) -> float:
        return PAD["top"] + (high - value) / (high - low) * plot_h

    grid, axis_y = [], []
    for tick in ticks:
        ty = y(tick)
        if ty < PAD["top"] - 1 or ty > PAD["top"] + plot_h + 1:
            continue
        grid.append(f'<line x1="{PAD["left"]}" y1="{ty:.1f}" '
                    f'x2="{WIDTH - PAD["right"]}" y2="{ty:.1f}" class="g"/>')
        label = f"{tick:g}"
        axis_y.append(f'<text x="{PAD["left"] - 8}" y="{ty + 4:.1f}" '
                      f'class="ay">{label}</text>')

    style = _label_style(span)
    x_ticks = 4
    axis_x = []
    for index in range(x_ticks + 1):
        when = first + (last - first) * (index / x_ticks)
        tx = x(when)
        anchor = "start" if index == 0 else ("end" if index == x_ticks else "middle")
        axis_x.append(f'<text x="{tx:.1f}" y="{HEIGHT - 8}" '
                      f'class="ax" text-anchor={anchor}>{esc(when.strftime(style))}</text>')

    coords = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in zip(times, values))
    area = (f"{PAD['left']},{PAD['top'] + plot_h} {coords} "
            f"{x(last):.1f},{PAD['top'] + plot_h}")

    # A polyline through one point draws nothing, so it is not emitted at all:
    # an element that exists and renders as nothing is harder to reason about
    # than one that is absent.
    if len(points) == 1:
        geometry = (f'<circle id=g-dot cx="{x(first):.1f}" '
                    f'cy="{y(values[0]):.1f}" r=3 class="dot"/>')
        note = ('<p class=note>One sample so far, shown as a point. The line '
                'appears once there are two.</p>')
    else:
        geometry = (f'<polygon id=g-area points="{area}" class="area"/>'
                    f'<polyline id=g-line points="{coords}" class="line"/>')
        note = ""

    payload = json.dumps({
        "points": [[int(t.timestamp() * 1000), round(v, 3)]
                   for t, v in zip(times, values)],
        "pad": PAD, "width": WIDTH, "height": HEIGHT, "unit": unit,
    }, separators=(",", ":"))

    return f"""
<figure class=chart>
<svg id=growth viewBox="0 0 {WIDTH} {HEIGHT}" role=img
     aria-label="{esc(title)} from {esc(first.strftime('%Y-%m-%d %H:%M'))} to
     {esc(last.strftime('%Y-%m-%d %H:%M'))}, {values[0]:.0f} to {values[-1]:.0f} {esc(unit)}">
  <g id=g-grid>{''.join(grid)}</g>
  {geometry}
  <g id=g-axis-y>{''.join(axis_y)}</g>
  <g id=g-axis-x>{''.join(axis_x)}</g>
</svg>
<script type=application/json id=growth-data>{payload}</script>
<div class=chartbar>
  <span class=note>Drag across the plot to zoom, scroll to zoom at the pointer,
  double-click to reset.</span>
  <button type=button id=growth-reset hidden>Reset zoom</button>
</div>
{note}
</figure>
<script>{_SCRIPT}</script>
"""


# Deliberately plain: no modules, no fetch, no framework. It rebuilds the three
# geometry groups from the data block and leaves the text of the axes to the
# same formatting rules the server used.
_SCRIPT = """
(function(){
  var svg=document.getElementById('growth');
  var data=document.getElementById('growth-data');
  if(!svg||!data||!svg.createSVGPoint) return;
  var d=JSON.parse(data.textContent), pts=d.points, pad=d.pad;
  if(!pts.length) return;
  var W=d.width,H=d.height,pw=W-pad.left-pad.right,ph=H-pad.top-pad.bottom;
  var full=[pts[0][0],pts[pts.length-1][0]], view=full.slice();
  var grid=document.getElementById('g-grid'),
      line=document.getElementById('g-line'),
      area=document.getElementById('g-area'),
      ay=document.getElementById('g-axis-y'),
      ax=document.getElementById('g-axis-x'),
      reset=document.getElementById('growth-reset');
  function fmt(ms,span){
    var t=new Date(ms),p=function(n){return(n<10?'0':'')+n};
    if(span<172800000) return p(t.getUTCDate())+' '+t.toLocaleString('en',{month:'short',timeZone:'UTC'})+' '+p(t.getUTCHours())+':'+p(t.getUTCMinutes());
    if(span<34560000000) return p(t.getUTCDate())+' '+t.toLocaleString('en',{month:'short',timeZone:'UTC'});
    return t.toLocaleString('en',{month:'short',timeZone:'UTC'})+' '+t.getUTCFullYear();
  }
  function nice(low,high){
    if(high<=low) high=low+1;
    var raw=(high-low)/4, mag=Math.pow(10,Math.floor(Math.log10(raw))||0), step=mag;
    [1,2,2.5,3,5,10].some(function(f){step=mag*f;return step>=raw});
    var out=[],v=Math.floor(low/step)*step;
    while(v<=high+step*0.001){ if(v>=low-step*0.001) out.push(Math.round(v*1e6)/1e6); v+=step; }
    return out;
  }
  function draw(){
    var span=Math.max(1,view[1]-view[0]);
    var vis=pts.filter(function(p){return p[0]>=view[0]&&p[0]<=view[1]});
    if(vis.length<2){ vis=[pts[0],pts[pts.length-1]]; }
    var vals=vis.map(function(p){return p[1]});
    var lo=Math.min.apply(null,vals), hi=Math.max.apply(null,vals);
    if(hi-lo<1e-9){lo-=1;hi+=1;}
    var h=(hi-lo)*0.08; lo-=h; hi+=h;
    var X=function(t){return pad.left+(t-view[0])/span*pw};
    var Y=function(v){return pad.top+(hi-v)/(hi-lo)*ph};
    var g=[],ly=[],lx=[];
    nice(lo,hi).forEach(function(t){
      var y=Y(t); if(y<pad.top-1||y>pad.top+ph+1) return;
      g.push('<line x1="'+pad.left+'" y1="'+y.toFixed(1)+'" x2="'+(W-pad.right)+'" y2="'+y.toFixed(1)+'" class="g"/>');
      ly.push('<text x="'+(pad.left-8)+'" y="'+(y+4).toFixed(1)+'" class="ay">'+t+'</text>');
    });
    for(var i=0;i<=4;i++){
      var t=view[0]+span*i/4, tx=X(t);
      lx.push('<text x="'+tx.toFixed(1)+'" y="'+(H-8)+'" class="ax" text-anchor="'+(i===0?'start':(i===4?'end':'middle'))+'">'+fmt(t,span)+'</text>');
    }
    var co=vis.map(function(p){return X(p[0]).toFixed(1)+','+Y(p[1]).toFixed(1)}).join(' ');
    line.setAttribute('points',co);
    area.setAttribute('points',pad.left+','+(pad.top+ph)+' '+co+' '+X(vis[vis.length-1][0]).toFixed(1)+','+(pad.top+ph));
    grid.innerHTML=g.join(''); ay.innerHTML=ly.join(''); ax.innerHTML=lx.join('');
    reset.hidden = (view[0]===full[0]&&view[1]===full[1]);
  }
  function at(evt){
    var p=svg.createSVGPoint(); p.x=evt.clientX; p.y=evt.clientY;
    var l=p.matrixTransform(svg.getScreenCTM().inverse());
    return l.x;
  }
  function toTime(px){
    var span=view[1]-view[0];
    return view[0]+Math.min(1,Math.max(0,(px-pad.left)/pw))*span;
  }
  var downX=null;
  svg.addEventListener('pointerdown',function(e){downX=at(e);svg.setPointerCapture(e.pointerId);});
  svg.addEventListener('pointerup',function(e){
    if(downX===null) return;
    var upX=at(e), a=toTime(Math.min(downX,upX)), b=toTime(Math.max(downX,upX));
    downX=null;
    var min=(view[1]-view[0])*0.005;
    if(b-a>min){view=[a,b];draw();}
  });
  svg.addEventListener('dblclick',function(){view=full.slice();draw();});
  svg.addEventListener('wheel',function(e){
    e.preventDefault();
    var span=view[1]-view[0], f=e.deltaY<0?0.6:1/0.6, t=toTime(at(e));
    var a=t-(t-view[0])*f, b=a+span*f;
    if(b-a<60000) return;
    if(a<full[0]){a=full[0];b=a+span*f;}
    if(b>full[1]){b=full[1];a=b-span*f;}
    view=[Math.max(full[0],a),Math.min(full[1],b)];draw();
  },{passive:false});
  if(reset) reset.addEventListener('click',function(){view=full.slice();draw();});
  draw();
})();
"""
