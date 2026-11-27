import assert from "node:assert/strict";
import test from "node:test";
import { solveFrameLayout } from "../lib/liveAspectLayout.js";

// Independent three-camera oracle. Try all 4^3 pair directions. Enumerate
// complete axis paths explicitly, then intersect triples of planes by Cramer's
// rule. No product search, pruning, seed layouts or water filling is reused.
const pairs = [[0,1], [0,2], [1,2]];
const dot = (a,b) => a.reduce((sum,v,i) => sum + v*b[i], 0);
const cross = ([a,b,c], [x,y,z]) => [b*z-c*y, c*x-a*z, a*y-b*x];
const sumArea = s => dot(s,s);
const unit = i => [0,1,2].map(j => Number(i===j));
const cmp = (a,b) => {
  for (let i=0;i<a.length;i++) if (Math.abs(a[i]-b[i])>1e-7) return Math.sign(a[i]-b[i]);
  return 0;
};

function constraints(code, width, height, k, minimumWidth, minimumHeight) {
  const axes = [Array.from({length:3},()=>[]), Array.from({length:3},()=>[])];
  for (const [i,j] of pairs) {
    const step = code % 4;
    code = Math.floor(code/4);
    axes[step >> 1][step%2 ? j : i].push(step%2 ? i : j);
  }
  const unique = new Map();
  function limit(a,b) {
    const key = a.join(",");
    if (!unique.has(key) || unique.get(key).b>b) unique.set(key,{a,b});
  }
  let possible = true;
  for (let dim=0;dim<2;dim++) {
    function visit(i,path) {
      if (path.includes(i)) { possible = false; return; }
      const chain = [...path,i];
      // Expand each max between natural size and the hard outer minimum.
      const minimum = dim ? minimumHeight : minimumWidth;
      const masks = minimum ? 2**chain.length : 1;
      for (let mask=0;mask<masks;mask++) {
        let b = (dim ? height : width) - 6*(chain.length-1);
        const a = [0,0,0];
        for (const [j,tile] of chain.entries()) {
          if (mask & (1<<j)) b-=minimum;
          else { a[tile]=dim ? 1/k[tile] : k[tile]; b-=dim ? 36 : 2; }
        }
        if (a.some(Boolean)) limit(a,b); else if (b<0) possible=false;
      }
      for (const j of axes[dim][i]) visit(j,chain);
    }
    for (let i=0;i<3;i++) visit(i,[]);
  }
  return possible ? [...unique.values()] : null;
}

function vertices(inequalities, extra, visit) {
  // Extra equality planes split regions where the order of sizes changes.
  // They are candidate vertex planes and do not constrain feasibility.
  const planes = [...inequalities,...extra];
  for (let i=0;i<planes.length;i++) for (let j=0;j<i;j++) for (let k=0;k<j;k++) {
    const [u,v,w] = [planes[i], planes[j], planes[k]];
    const a=cross(v.a,w.a), b=cross(w.a,u.a), c=cross(u.a,v.a), det=dot(u.a,a);
    if (Math.abs(det)<1e-10) continue;
    const s=a.map((a0,m)=>(u.b*a0 + v.b*b[m] + w.b*c[m])/det);
    if (inequalities.every(q => dot(q.a,s)<=q.b+1e-8)) visit(s);
  }
}

function oracle(width,height,ratios,minimumWidth,minimumHeight) {
  const k=ratios.map(Math.sqrt);
  const branches=new Map();
  for(let code=0;code<64;code++) {
    const rules=constraints(code,width,height,k,minimumWidth,minimumHeight);
    if (rules) branches.set(rules.map(c=>[...c.a,c.b].join("|")).sort().join("/"),rules);
  }
  const floor = sizes => sizes.map((s,i)=>({a:unit(i).map(x=>-x),b:-s}));
  const equal = pairs.map(([i,j])=>({a:unit(i).map((v,m)=>v-Number(m===j)),b:0}));
  const key = s => [...s.slice().sort((a,b)=>a-b),...s];
  let ref=null;
  for (const rules of branches.values()) vertices([...rules,...floor([0,0,0])],equal,s=>{
    if (!ref || cmp(key(s),key(ref))>0) ref=s;
  });
  assert.ok(ref && ref.every(s=>s>0));
  let best=sumArea(ref);
  for (let winner=0;winner<3;winner++) {
    const lower=ref.map((s,i)=>s*Math.sqrt(i===winner ? 1.25 : .9));
    for (const rules of branches.values()) vertices([...rules,...floor(lower)],[],s=>{
      best=Math.max(best,sumArea(s));
    });
  }
  return {ref:ref.map(s=>s*s),best};
}

test("global reference per ID and optimal area against all pair directions for three cameras", () => {
  const cases=[
    [1800,720,[16/9,16/9,16/9],220], [430,818,[4,9/16,1],220],
    [880,570,[.25,1,4],220], [1600,900,[16/9,1,9/16],0],
    [1023.75,721.5,[4/3,2.4,.72],220], [650,351,[.5,4,.5],180],
    [931,463,[2,2,.45],0], [480,870,[.25,.3,.5],220],
  ];
  let seed = 137;
  function pick(limit) {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed % limit;
  }
  const formats = [0.25, 0.5625, 0.8, 1, 4/3, 16/9, 2.4, 4];
  for (let i=0;i<400;i++) {
    cases.push([330+pick(1500),240+pick(840),Array.from({length:3},()=>formats[pick(31)%formats.length]),i%3 ? 220 : 0]);
  }
  for (let i=0;i<16;i++) {
    cases.push([430+pick(840),440+pick(380),Array.from({length:3},()=>formats[pick(31)%formats.length]),
      110+pick(60),80+pick(60)]);
  }
  for (const [width,height,ratios,minimumWidth,minimumHeight=0] of cases) {
    const tiles=ratios.map((_,i)=>({id:String(i),cameraId:String(i)}));
    const cameras=ratios.map((r,i)=>({id:i,stream_dimensions:{main:{width:r,height:1}}}));
    const result=solveFrameLayout(tiles,cameras,{width,height},{minimumWidth,minimumHeight});
    const {ref,best}=oracle(width,height,ratios,minimumWidth,minimumHeight);
    const near=(a,b)=>assert.ok(Math.abs(a-b)<=1e-8*Math.max(1,b),
      JSON.stringify({width,height,ratios,minimumWidth,minimumHeight,observed:a,expected:b}));
    assert.equal(result.status,"optimal-numeric");
    result.frames.forEach((f,i)=>near(f.referenceArea,ref[i]));
    near(result.area,best);
  }
});
