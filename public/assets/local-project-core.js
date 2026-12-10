/* Local AIS projects. No network, storage, provider calls or generated-product writes. */
(function(root,factory){const api=factory(root.VesselModel||(typeof require==='function'?require('./vessel-model.js'):null));if(typeof module==='object'&&module.exports)module.exports=api;else root.LocalProjectCore=api;})(globalThis,VM=>{
  'use strict';
  const SCHEMA='VOODOO_LOCAL_PROJECT_V2',LEGACY_SCHEMA='VOODOO_LOCAL_PROJECT_V1',CONTEXT_SCHEMA='VOODOO_LOCAL_WORKFLOW_CONTEXT_V1',MAX_POINTS=50000,MAX_PROJECTS=8,MAX_FILE=10*1024*1024,MAX_PROJECT_BYTES=20*1024*1024;
  const clean=v=>String(v??'').trim().slice(0,180);
  const field=v=>String(v??'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^a-z0-9]/g,'');
  const ALIASES={mmsi:['mmsi','maritimemobileserviceidentity'],imo:['imo','imonumber','imono'],callsign:['callsign','call','rufzeichen'],name:['name','shipname','vesselname','vessel','schiffsname'],latitude:['lat','latitude','breite','breitengrad'],longitude:['lon','lng','long','longitude','lange','langengrad'],observed_at:['timestamp','time','datetime','dateandtime','positiontime','positiontimestamp','timestamputc','datetimeutc','timeutc','observedat','lastseenutc'],date:['date','datum'],sog:['sog','speed','speedoverground'],cog:['cog','course','courseoverground']};
  function canonical(name){
    const key=field(name);
    return Object.keys(ALIASES).find(k=>ALIASES[k].includes(key));
  }
  const id=()=>globalThis.crypto?.randomUUID?.()||`local-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  function timestamp(value,utc=false){
    if(value!=null&&typeof value!=='string'&&typeof value!=='number')throw Error('Invalid timestamp; use ISO date/time');
    let s=String(value??'').trim();
    if(!s)throw Error('Observation time is missing');
    if(/^\d{10}(?:\.\d+)?$/.test(s))s=new Date(Number(s)*1000).toISOString();
    else if(/^\d{13}$/.test(s))s=new Date(Number(s)).toISOString();
    else {s=s.replace(' ','T');if(!/(Z|[+-]\d\d:\d\d)$/i.test(s)){if(!utc)throw Error('Timestamp needs a UTC offset or the explicit UTC option');s+='Z';}}
    if(!/^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(Z|[+-]\d\d:\d\d)$/i.test(s))throw Error('Invalid timestamp; use ISO date/time');
    const ms=Date.parse(s);if(!Number.isFinite(ms))throw Error('Invalid timestamp');
    // Date.parse normalizes February 30; reject that rather than inventing an observation day.
    const day=s.slice(0,10),d=new Date(day+'T00:00:00Z');if(!Number.isFinite(d.getTime())||d.toISOString().slice(0,10)!==day)throw Error('Invalid calendar date');
    return new Date(ms).toISOString();
  }
  function timestampInLabel(value){
    const label=typeof value==='string'?value.trim():'';
    return /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?$/i.test(label)?label:'';
  }
  function number(value){
    if(typeof value==='number'&&Number.isFinite(value))return value;
    if(typeof value!=='string')throw Error('Invalid coordinate');
    const s=value.trim().replace(',','.');
    if(!/^[-+]?\d+(?:\.\d+)?$/.test(s))throw Error('Invalid coordinate');
    return Number(s);
  }
  const hasVesselIdentity=p=>Boolean(p.imo||p.mmsi||p.callsign);
  function identity(row,defaults={},required=true){
    const out={};for(const key of ['imo','mmsi','callsign','name'])out[key]=clean(row[key]||defaults[key]);
    if(out.imo&&!VM.imo(out.imo))throw Error('Invalid IMO number/check digit');
    if(out.mmsi&&!VM.mmsi(out.mmsi))throw Error('Invalid MMSI');
    out.imo=out.imo?VM.imo(out.imo):'';out.mmsi=out.mmsi?VM.mmsi(out.mmsi):'';out.callsign=out.callsign.toUpperCase();
    if(required&&!hasVesselIdentity(out))throw Error('MMSI, IMO or callsign required; names alone cannot identify a vessel');
    return out;
  }
  function observation(row,defaults={},utc=false,localTrack=null){
    const basis=typeof row.position_timestamp_basis==='string'?clean(row.position_timestamp_basis):'';
    if(row.position_timestamp_valid===false||row.timestamp_valid===false||row.data_quality?.timestamp_repaired||/_(fallback|invalid)$/i.test(basis))throw Error('Source marks the observation time as unreliable');
    const p={...identity(row,defaults,localTrack===null),latitude:number(row.latitude),longitude:number(row.longitude),observed_at:timestamp(row.observed_at,utc)};
    if(!VM.coordinates(p))throw Error('Coordinate outside latitude/longitude range');
    if(!hasVesselIdentity(p))p.local_track=localTrack;
    if(row.position_timestamp_valid===true)p.position_timestamp_valid=true;
    if(row.timestamp_valid===true)p.timestamp_valid=true;
    if(basis)p.position_timestamp_basis=basis;
    const length=VM.lengthMeters(row);if(Number.isFinite(length))p.length_m=length;
    for(const key of ['sog','cog'])if(row[key]!=null&&String(row[key]).trim()!==''){const n=number(row[key]);if(n<0||n>(key==='sog'?150:360))throw Error('Invalid '+key);p[key]=n;}
    return p;
  }
  function csvRows(text,delimiter){
    const rows=[];let row=[],cell='',quoted=false,closed=false;
    function push(){row.push(cell.trim());cell='';closed=false;}
    for(let i=0;i<text.length;i++){
      const c=text[i];
      if(quoted){if(c==='"'){if(text[i+1]==='"'){cell+='"';i++;}else{quoted=false;closed=true;}}else cell+=c;continue;}
      if(c==='"'){if(cell.trim()||closed)throw Error('Invalid CSV quote');cell='';quoted=true;}
      else if(c===delimiter)push();
      else if(c==='\n'||c==='\r'){if(c==='\r'&&text[i+1]==='\n')i++;push();if(row.some(Boolean))rows.push(row);row=[];if(rows.length>MAX_POINTS+30)throw Error('CSV exceeds the point limit');}
      else {if(closed&&!/\s/.test(c))throw Error('Unexpected text after CSV quote');cell+=c;}
    }
    if(quoted)throw Error('Unclosed CSV quote');push();if(row.some(Boolean))rows.push(row);return rows;
  }
  const hasGeometryColumns=columns=>columns.includes('__geometry')&&columns.includes('__properties');
  function parseCSV(text,{defaults={},assumeUTC=false}={}){
    if(text.length>MAX_FILE)throw Error('CSV exceeds 10 MiB');text=text.replace(/^\uFEFF/,'');
    let rows,index;
    for(const separator of [',',';','\t']){
      let candidate;try{candidate=csvRows(text,separator);}catch(e){if(separator===','&&text.includes(',')&&!text.includes(';')&&!text.includes('\t'))throw e;continue;}
      const at=candidate.slice(0,25).findIndex(row=>{
        const keys=row.map(canonical);
        return hasGeometryColumns(row)||(keys.includes('latitude')&&keys.includes('longitude'));
      });
      if(at>=0){rows=candidate;index=at;break;}
    }
    if(!rows)throw Error('CSV needs latitude and longitude columns or embedded geometry and properties');
    const columns=rows[index],header=columns.map(canonical);
    const utc=assumeUTC||columns.some(v=>canonical(v)==='observed_at'&&/utc/i.test(v));
    if(hasGeometryColumns(columns))return parseGeometryCSV(rows,index,{defaults,assumeUTC:utc});
    const known=header.filter(Boolean);if(new Set(known).size!==known.length)throw Error('Ambiguous duplicate CSV columns');
    const observations=[],issues=[];let rejected=0;
    for(let i=index+1;i<rows.length;i++){
      try{
        if(rows[i].length!==header.length)throw Error('Column count differs from header');
        const item={};header.forEach((key,n)=>{if(key)item[key]=rows[i][n];});
        if(item.date&&item.observed_at&&!/^\d{4}-\d\d-\d\d/.test(item.observed_at))item.observed_at=item.date+'T'+item.observed_at;
        observations.push(observation(item,defaults,utc));
      }catch(e){rejected++;if(issues.length<10)issues.push(`Row ${i+1}: ${e.message}`);}
    }
    return {observations,routes:[],rejected,issues,columns};
  }
  function parseGeometryCSV(rows,index,options){
    const columns=rows[index];
    const shapeColumn=columns.indexOf('__geometry'),propertiesColumn=columns.indexOf('__properties');
    if(shapeColumn!==columns.lastIndexOf('__geometry')||propertiesColumn!==columns.lastIndexOf('__properties'))throw Error('Ambiguous embedded geometry or properties columns');
    const {result,reject,geometry}=trackGeometryReader('CSV',options);
    for(let i=index+1;i<rows.length;i++){
      const row=rows[i],label=`Row ${i+1}`;
      if(row.length!==columns.length){reject(label,'Column count differs from header');continue;}
      let shape,properties;
      try{
        shape=JSON.parse(row[shapeColumn]);
        properties=JSON.parse(row[propertiesColumn]||'{}');
      }catch{
        reject(label,'Invalid embedded geometry or properties JSON');
        continue;
      }
      geometry(shape,properties,label);
    }
    return {...result,columns};
  }
  function routeCoordinates(coords){
    if(!Array.isArray(coords)||coords.length<2)throw Error('Route needs at least two coordinates');
    if(coords.length>MAX_POINTS)throw Error('Route exceeds the point limit');
    return coords.map(pair=>{
      if(!Array.isArray(pair)||pair.length<2)throw Error('Invalid route coordinate');
      const longitude=number(pair[0]),latitude=number(pair[1]);
      if(!VM.coordinates({longitude,latitude}))throw Error('Coordinate outside latitude/longitude range');
      return [longitude,latitude];
    });
  }
  function trackCollector(format){
    const result={observations:[],routes:[],rejected:0,issues:[]};
    let vertices=0;
    function reject(label,message){
      result.rejected++;
      if(result.issues.length<10)result.issues.push(`${label}: ${message}`);
    }
    function add(label,read){
      let item;
      try{item=read();}
      catch(error){
        reject(label,error.message);
        return;
      }
      if(Array.isArray(item))result.observations.push(...item);
      else {result.routes.push(item);vertices+=item.coordinates.length;}
      if(result.observations.length+vertices>MAX_POINTS)throw Error(`${format} exceeds the point limit`);
    }
    return {result,add,reject};
  }
  const elements=(node,name)=>Array.from(node.getElementsByTagName('*')).filter(n=>n.localName===name);
  function parseKML(text,{defaults={},assumeUTC=false,Parser=globalThis.DOMParser}={}){
    if(text.length>MAX_FILE)throw Error('KML exceeds 10 MiB');
    if(/<!DOCTYPE|<!ENTITY/i.test(text))throw Error('KML DTDs/entities are not supported');
    if(!Parser)throw Error('KML requires the browser XML parser');
    const doc=new Parser().parseFromString(text,'application/xml');
    if(elements(doc,'parsererror').length||doc.documentElement?.localName!=='kml')throw Error('Invalid KML XML');
    if(elements(doc,'NetworkLink').length)throw Error('Linked KML is not loaded; import a self-contained file');
    const {result,add}=trackCollector('KML');
    let localTrack=0;
    for(const placemark of elements(doc,'Placemark')){
      const placemarkName=elements(placemark,'name')[0]?.textContent||'';
      const labelTime=timestampInLabel(placemarkName);
      const meta={name:labelTime?'':placemarkName};
      for(const n of [...elements(placemark,'Data'),...elements(placemark,'SimpleData')]){
        const key=canonical(n.getAttribute('name'));if(key)meta[key]=n.localName==='Data'?(elements(n,'value')[0]?.textContent||''):n.textContent;
      }
      const when=elements(placemark,'TimeStamp')[0];
      if(!clean(meta.observed_at))meta.observed_at=(when&&elements(when,'when')[0]?.textContent?.trim())||labelTime;
      const label=clean(meta.name)||'Placemark';
      for(const track of elements(placemark,'Track')){
        const group=localTrack++;
        add(label,()=>{
          const times=elements(track,'when'),coords=elements(track,'coord');
          if(times.length!==coords.length||!times.length)throw Error('Track times and coordinates must have matching lengths');
          if(coords.length>MAX_POINTS)throw Error('KML track exceeds the point limit');
          return coords.map((coord,i)=>{
            const [longitude,latitude]=coord.textContent.trim().split(/\s+/);
            return observation({...meta,longitude,latitude,observed_at:times[i].textContent},defaults,assumeUTC,group);
          });
        });
      }
      for(const point of elements(placemark,'Point')){
        const group=localTrack++;
        add(label,()=>{
          const [longitude,latitude]=(elements(point,'coordinates')[0]?.textContent||'').trim().split(',');
          return [observation({...meta,longitude,latitude},defaults,assumeUTC,group)];
        });
      }
      for(const line of elements(placemark,'LineString'))add(label,()=>{
        const coords=(elements(line,'coordinates')[0]?.textContent||'').trim().split(/\s+/).map(v=>v.split(','));
        return {...identity(meta,defaults,false),coordinates:routeCoordinates(coords)};
      });
    }
    if(!result.observations.length&&!result.routes.length&&!result.rejected)throw Error('KML contains no supported track points or lines');
    return result;
  }
  function jsonTrackRow(value){
    if(!value||typeof value!=='object'||Array.isArray(value))return {};
    const row={},labelTime=timestampInLabel(value.name);
    for(const [fieldName,fieldValue] of Object.entries(value)){
      if(fieldName==='name'&&labelTime)continue;
      const key=canonical(fieldName);
      if(key&&(typeof fieldValue==='string'||typeof fieldValue==='number'))row[key]??=fieldValue;
    }
    // Prefer the normalized observation time and carry explicit source quality through validation.
    row.observed_at=value.observed_at??row.observed_at;
    if(!clean(row.observed_at)&&labelTime)row.observed_at=labelTime;
    for(const key of ['position_timestamp_valid','timestamp_valid','position_timestamp_basis','data_quality'])row[key]=value?.[key];
    const length=VM.lengthMeters(value);
    if(Number.isFinite(length))row.length_m=length;
    return row;
  }
  function pointObservation(row,coordinates,defaults,assumeUTC,group){
    if(coordinates!=null){
      if(!Array.isArray(coordinates)||coordinates.length<2)throw Error('Invalid point coordinates');
      const [longitude,latitude]=coordinates;
      row={...row,longitude,latitude};
    }
    return observation(row,defaults,assumeUTC,group);
  }
  function trackGeometryReader(format,{defaults,assumeUTC}){
    const {result,add,reject}=trackCollector(format);
    let nextTrack=0;
    function line(coordinates,row,times,label){
      const group=nextTrack++;
      add(label,()=>{
        const coords=routeCoordinates(coordinates);
        if(times===undefined)return {...identity(row,defaults,false),coordinates:coords};
        if(!Array.isArray(times)||times.length!==coords.length)throw Error('Track times and coordinates must have matching lengths');
        return coords.map((xy,i)=>pointObservation({...row,observed_at:times[i]},xy,defaults,assumeUTC,group));
      });
    }
    function geometry(shape,properties,label){
      const row=jsonTrackRow(properties);
      const times=properties?.coordTimes??properties?.coord_times??properties?.timestamps;
      if(shape?.type==='LineString')line(shape.coordinates,row,times,label);
      else if(shape?.type==='MultiLineString'&&Array.isArray(shape.coordinates)&&shape.coordinates.length){
        if(times!==undefined&&(!Array.isArray(times)||times.length!==shape.coordinates.length||!times.every(Array.isArray))){
          reject(label,'MultiLineString needs a timestamp array for each line');
          return;
        }
        shape.coordinates.forEach((coords,i)=>line(coords,row,times?.[i],`${label}, line ${i+1}`));
      }else{
        const group=nextTrack++;
        add(label,()=>{
          if(shape?.type!=='Point')throw Error('Expected a Point, LineString or MultiLineString geometry');
          if(shape.coordinates==null)throw Error('Missing point coordinates');
          return [pointObservation(row,shape.coordinates,defaults,assumeUTC,group)];
        });
      }
    }
    return {result,add,reject,line,geometry};
  }
  function parseTrackJSON(text,{defaults={},assumeUTC=false}={}){
    if(text.length>MAX_FILE)throw Error('JSON exceeds 10 MiB');
    let raw;
    try{raw=JSON.parse(text.replace(/^\uFEFF/,''));}
    catch{throw Error('Invalid JSON syntax');}
    if([SCHEMA,LEGACY_SCHEMA].includes(raw?.schema))throw Error('Use Open project files to load a saved Voodoo project');
    const {result,add,line,geometry}=trackGeometryReader('JSON',{defaults,assumeUTC});
    if(raw?.type==='FeatureCollection'&&Array.isArray(raw.features)){
      raw.features.forEach((feature,i)=>geometry(feature?.geometry,feature?.properties,`Feature ${i+1}`));
    }else if(raw?.type==='Feature')geometry(raw.geometry,raw.properties,'Feature');
    else if(['Point','LineString','MultiLineString'].includes(raw?.type))geometry(raw,raw.properties??raw,'Geometry');
    else if(!raw?.type&&Array.isArray(raw?.coordinates)&&Array.isArray(raw.coordinates[0]))line(raw.coordinates,jsonTrackRow(raw),raw.coordTimes??raw.coord_times??raw.timestamps,'Route');
    else if(Array.isArray(raw)&&Array.isArray(raw[0]))line(raw,{},undefined,'Route');
    else {
      const key=['points','positions','observations','contacts','items'].find(name=>Array.isArray(raw?.[name]));
      const rows=Array.isArray(raw)?raw:key?raw[key]:null;
      const meta=jsonTrackRow(raw),fallback={...defaults};
      const grouped=key==='points'||key==='positions';
      if(grouped&&Array.isArray(rows[0])){
        line(rows,meta,raw.coordTimes??raw.coord_times??raw.timestamps,'Route');
      }else if(rows){
        for(const fieldName of ['imo','mmsi','callsign','name'])if(meta[fieldName])fallback[fieldName]=meta[fieldName];
        rows.forEach((value,i)=>{
          add(`Row ${i+1}`,()=>[pointObservation(jsonTrackRow(value),value?.coordinates,fallback,assumeUTC,grouped?0:i)]);
        });
      }else if(meta.latitude!=null||meta.longitude!=null||Array.isArray(raw?.coordinates)){
        add('Position',()=>[pointObservation(meta,raw.coordinates,defaults,assumeUTC,0)]);
      }else{
        throw Error('Expected GeoJSON, a JSON coordinate line or position records');
      }
    }
    if(!result.observations.length&&!result.routes.length&&!result.rejected)throw Error('JSON contains no track points or lines');
    return result;
  }
  function emptyContext(){return {schema:CONTEXT_SCHEMA,captured_at:null,scope:'matched_vessels_only',observations:[]};}
  function newProject(label='Local session'){return {schema:SCHEMA,id:id(),label:clean(label)||'Local session',created_at:new Date().toISOString(),imports:[],decisions:{},workflow_context:emptyContext(),project_period:null};}
  function count(projects){return projects.reduce((sum,p)=>sum+(p.workflow_context?.observations.length||0)+p.imports.reduce((n,f)=>n+f.observations.length+f.routes.reduce((m,r)=>m+r.coordinates.length,0),0),0);}
  function validatePeriod(value){
    if(!value||typeof value!=='object')throw Error('Choose a project start and end time');
    const period={start:timestamp(value.start),end:timestamp(value.end)};
    if(Date.parse(period.start)>Date.parse(period.end))throw Error('Project start must not be later than the end');
    return period;
  }
  function projectPeriod(projects,{savedSelection=false}={}){
    let min=Infinity,max=-Infinity;
    for(const project of projects){
      if(savedSelection&&project.project_period){const period=validatePeriod(project.project_period);min=Math.min(min,Date.parse(period.start));max=Math.max(max,Date.parse(period.end));continue;}
      for(const row of [...project.imports.flatMap(f=>f.observations),...(project.workflow_context?.observations||[])]){const t=VM.observed(row);if(Number.isFinite(t)){min=Math.min(min,t);max=Math.max(max,t);}}
    }
    return Number.isFinite(min)?{start:new Date(min).toISOString(),end:new Date(max).toISOString()}:null;
  }
  function inWindow(row,{hours=336,now=Date.now(),period=null}={}){
    const t=VM.observed(row);
    return Number.isFinite(t)&&(period?t>=Date.parse(period.start)&&t<=Date.parse(period.end):t>=now-hours*3600000&&t<=now+300000);
  }
  function contextObservation(row){
    const time=VM.observed(row);if(!Number.isFinite(time)||!VM.coordinates(row))throw Error('Invalid saved workflow observation');
    // Preserve usable timestamps, source and accuracy semantics; never copy arbitrary provider fields or endpoints.
    const p=observation({imo:VM.imo(row.imo),mmsi:VM.mmsi(row.mmsi),callsign:row.callsign,name:row.name,latitude:row.latitude,longitude:row.longitude,observed_at:new Date(time).toISOString()});
    for(const key of ['sog','cog']){const n=Number(row[key]);if(row[key]!=null&&row[key]!==''&&Number.isFinite(n)&&n>=0&&n<=(key==='sog'?150:360))p[key]=n;}
    p.source_provider=VM.source(row);
    for(const key of ['position_timestamp_basis','upstream_source'])if(row[key]!=null)p[key]=clean(row[key]);
    if(typeof row.position_is_exact==='boolean')p.position_is_exact=row.position_is_exact;
    if(row.identity_conflict===true)p.identity_conflict=true;
    // Keep display evidence in the local file; no generated/shared product is changed.
    for(const key of ['sanctioned','shadow_fleet','false_flag','false_flag_candidate','false_flag_hard_watch','known_voi_match','behavioral_voi','neutral_tanker_context','sanctions_listed_historical','to_russia_declared','from_russia_confirmed','recent_russian_portcall_confirmed_10d','recent_russian_portcall_unconfirmed_10d'])if(typeof row[key]==='boolean')p[key]=row[key];
    if(Array.isArray(row.categories))p.categories=row.categories.slice(0,20).map(clean);
    for(const key of ['destination','last_port_name','last_port_unlocode','last_ru_port','last_ru_port_unlocode','last_ru_port_date','port_codes_seen','source_list','source_status','source_last_checked','sanctions_verification_status','recent_ru_portcall_confidence','recent_ru_portcall_basis','recent_ru_portcall_started_at','recent_ru_portcall_until'])if(row[key]!=null)p[key]=clean(row[key]);
    return p;
  }
  function withWorkflowContext(project,workflow,options={}){
    const context=project.workflow_context||emptyContext(),byId=new Map(context.observations.map(p=>[fingerprint(p),p]));
    let added=false;
    for(const row of indexed([project],workflow).rows)if(row.origin==='workflow'&&!row._saved_context&&inWindow(row,options)){
      const p=contextObservation(row),key=fingerprint(p);if(!byId.has(key)){byId.set(key,p);added=true;}
    }
    const next={...project,workflow_context:{...context,captured_at:added?new Date().toISOString():context.captured_at,observations:[...byId.values()]}};
    if(count([next])>MAX_POINTS)throw Error('Project including workflow context exceeds 50,000 points');
    serialize(next);return next;
  }
  function addImport(project,parsed,label,format){
    if(!parsed.observations.length&&!parsed.routes.length)throw Error('No usable observations or routes; review the import fields');
    const file={id:id(),label:clean(label),format,observations:parsed.observations,routes:parsed.routes};
    const next={...project,imports:[...project.imports,file]};if(count([next])>MAX_POINTS)throw Error('Project exceeds 50,000 points');
    serialize(next);return next;
  }
  function serialize(project){const text=JSON.stringify(project,null,2);if(new TextEncoder().encode(text).length>MAX_PROJECT_BYTES)throw Error('Project exceeds 20 MiB');return text;}
  function loadProject(text){
    if(new TextEncoder().encode(text).length>MAX_PROJECT_BYTES)throw Error('Project exceeds 20 MiB');
    const raw=JSON.parse(text);
    if(![SCHEMA,LEGACY_SCHEMA].includes(raw.schema)||typeof raw.id!=='string'||!raw.id||raw.id.length>100||!Array.isArray(raw.imports)||raw.imports.length>500)throw Error('Unsupported project file');
    const p={schema:SCHEMA,id:raw.id,label:clean(raw.label),created_at:timestamp(raw.created_at),imports:[],decisions:{},workflow_context:emptyContext(),project_period:raw.project_period?validatePeriod(raw.project_period):null};
    const ids=new Set();
    for(const file of raw.imports){
      if(typeof file.id!=='string'||!file.id||file.id.length>100||ids.has(file.id)||!Array.isArray(file.observations)||file.observations.length>MAX_POINTS||!Array.isArray(file.routes))throw Error('Invalid project import');ids.add(file.id);
      const observations=file.observations.map(r=>{
        const group=r.local_track;
        if(group!=null&&(!Number.isSafeInteger(group)||group<0))throw Error('Invalid local track group');
        return observation(r,{},false,group??null);
      });
      const f={id:file.id,label:clean(file.label),format:clean(file.format),observations,routes:[]};
      for(const r of file.routes){if(!Array.isArray(r.coordinates)||r.coordinates.some(c=>!Array.isArray(c)||c.length!==2))throw Error('Invalid project coordinate');f.routes.push({...identity(r,{},false),coordinates:routeCoordinates(r.coordinates)});}
      p.imports.push(f);if(count([p])>MAX_POINTS)throw Error('Project exceeds 50,000 points');
    }
    if(raw.decisions&&typeof raw.decisions==='object'&&!Array.isArray(raw.decisions))for(const [key,value] of Object.entries(raw.decisions)){if(key.length<20000&&typeof value==='string'&&value.length<1000)p.decisions[key]=value;}
    if(raw.workflow_context!=null){
      const c=raw.workflow_context;
      if(c.schema!==CONTEXT_SCHEMA||c.scope!=='matched_vessels_only'||!Array.isArray(c.observations)||c.observations.length>MAX_POINTS||c.observations.length&&!c.captured_at)throw Error('Invalid saved workflow context');
      p.workflow_context={schema:CONTEXT_SCHEMA,scope:c.scope,captured_at:c.captured_at?timestamp(c.captured_at):null,observations:c.observations.map(contextObservation)};
      if(count([p])>MAX_POINTS)throw Error('Project including workflow context exceeds 50,000 points');
    }else if(raw.schema===SCHEMA)throw Error('Project workflow context is missing');
    return p;
  }
  function fingerprint(p){return JSON.stringify([VM.imo(p.imo),VM.mmsi(p.mmsi),clean(p.callsign).toUpperCase(),VM.observed(p),VM.coordinates(p)]);}
  function indexed(projects,workflow){
    const saved=projects.flatMap(project=>(project.workflow_context?.observations||[]).map(p=>({...p,project_id:project.id,project_label:project.label,_saved_context:true,_context_saved_at:project.workflow_context.captured_at})));
    // Prefer the live copy of an identical observation. Stable IDs keep saved conflict decisions usable offline.
    const workflowRows=new Map([...saved,...workflow].filter(p=>VM.coordinates(p)&&Number.isFinite(VM.observed(p))&&VM.source(p)!=='global_fishing_watch').map(p=>[fingerprint(p),{...p,id:'workflow:'+fingerprint(p),origin:'workflow'}]));
    const rows=[...workflowRows.values()];
    const routes=[];
    for(const project of projects)for(const f of project.imports){
      f.observations.forEach((p,n)=>rows.push({...p,id:JSON.stringify([project.id,f.id,n]),origin:'local',project_id:project.id,project_label:project.label,import_id:f.id,file_label:f.label}));
      f.routes.forEach(r=>routes.push({...r,project_id:project.id,project_label:project.label,file_label:f.label}));
    }
    const mmsiImo=new Map(),blockedMmsis=new Set(rows.filter(p=>p._saved_context&&p.identity_conflict).map(p=>VM.mmsi(p.mmsi)).filter(Boolean));
    for(const p of rows){const i=VM.imo(p.imo),m=VM.mmsi(p.mmsi);if(i&&m){if(!mmsiImo.has(m))mmsiImo.set(m,new Set());mmsiImo.get(m).add(i);}}
    function strong(p){const i=VM.imo(p.imo),m=VM.mmsi(p.mmsi),aliases=mmsiImo.get(m);return i?'imo:'+i:m?(aliases?.size===1?'imo:'+[...aliases][0]:'mmsi:'+m):'';}
    const calls=new Map();for(const p of rows){const c=clean(p.callsign).toUpperCase(),s=strong(p);if(c&&s){if(!calls.has(c))calls.set(c,new Set());calls.get(c).add(s);}}
    function bind(p){
      if(p.origin==='local'&&p.local_track!=null)return {...p,identity:'local-track:'+JSON.stringify([p.project_id,p.import_id,p.local_track]),identity_conflict:false};
      const c=clean(p.callsign).toUpperCase(),aliases=calls.get(c);return {...p,identity:strong(p)||(aliases?.size===1?[...aliases][0]:'callsign:'+c),identity_conflict:Boolean(p._saved_context&&p.identity_conflict||blockedMmsis.has(VM.mmsi(p.mmsi))||mmsiImo.get(VM.mmsi(p.mmsi))?.size>1||(!strong(p)&&aliases?.size>1))};
    }
    const bound=rows.map(bind),boundRoutes=routes.map(r=>hasVesselIdentity(r)?bind(r):r),localIdentities=new Set([...bound.filter(p=>p.origin==='local'),...boundRoutes].map(p=>p.identity).filter(Boolean));
    return {rows:bound.filter(p=>localIdentities.has(p.identity)),routes:boundRoutes,localIdentities};
  }
  function reconcile(projects,workflow,{hours=336,now=Date.now(),period=null}={}){
    if(period)period=validatePeriod(period);
    const data=indexed(projects,workflow),groups=new Map(),conflicts=[],managed=new Set();
    data.rows=data.rows.filter(p=>inWindow(p,{hours,now,period}));
    for(const p of data.rows){if(!groups.has(p.identity))groups.set(p.identity,[]);groups.get(p.identity).push(p);if(p.origin==='workflow')managed.add(fingerprint(p));}
    const decisions=new Map();for(const project of projects)for(const [key,value] of Object.entries(project.decisions||{})){if(!decisions.has(key))decisions.set(key,new Set());decisions.get(key).add(value);}
    const models=[];let comparisons=0;
    for(const [identity,rows] of groups){
      const sorted=[...new Map(rows.map(p=>[p.id,p])).values()].sort((a,b)=>VM.observed(a)-VM.observed(b)||a.id.localeCompare(b.id));
      const parent=new Map();const find=x=>{let n=x;while(parent.get(n)!==n)n=parent.get(n);return n;};
      // A standalone track has no competing identity or source; only simultaneous discrepancies are conflicts.
      const comparisonWindow=rows[0].local_track==null?300000:0;
      for(let i=0;i<sorted.length;i++)for(let j=i+1;j<sorted.length&&VM.observed(sorted[j])-VM.observed(sorted[i])<=comparisonWindow;j++){
        if(++comparisons>2000000)throw Error('Too many overlapping observations; split the input files');
        const a=sorted[i],b=sorted[j];if(a.origin==='workflow'&&b.origin==='workflow')continue;
        const distance=VM.distance(VM.coordinates(a),VM.coordinates(b));
        if(distance<=(VM.observed(a)===VM.observed(b)?1:1852))continue;
        if(!parent.has(a.id))parent.set(a.id,a.id);if(!parent.has(b.id))parent.set(b.id,b.id);parent.set(find(a.id),find(b.id));
      }
      const sets=new Map();for(const p of sorted)if(parent.has(p.id)){const key=find(p.id);if(!sets.has(key))sets.set(key,[]);sets.get(key).push(p);}
      const excluded=new Set(),unresolved=new Set();
      for(const alternatives of sets.values()){
        const key=JSON.stringify(alternatives.map(p=>p.id).sort()),choices=decisions.get(key),winner=choices?.size===1?[...choices][0]:null;
        const resolved=alternatives.some(p=>p.id===winner);
        conflicts.push({key,identity,alternatives,winner:resolved?winner:null});
        for(const p of alternatives)if(resolved&&p.id!==winner)excluded.add(p.id);else if(!resolved)unresolved.add(p.id);
      }
      const points=sorted.filter(p=>!excluded.has(p.id)),segments=[],gaps=[];
      for(let i=1;i<points.length;i++){
        const a=points[i-1],b=points[i],hours=(VM.observed(b)-VM.observed(a))/3600000,distance=VM.distance(VM.coordinates(a),VM.coordinates(b));
        if(hours===0&&distance<1)continue;
        if(unresolved.has(a.id)||unresolved.has(b.id)||a.identity_conflict||b.identity_conflict||hours<=0||hours>12||distance/1852/hours>60){gaps.push({a,b});continue;}
        segments.push({a,b});
      }
      models.push({identity,points,segments,gaps,unresolved});
    }
    return {...data,models,conflicts,managed};
  }
  return {SCHEMA,LEGACY_SCHEMA,MAX_POINTS,MAX_PROJECTS,MAX_FILE,MAX_PROJECT_BYTES,parseCSV,parseKML,parseTrackJSON,newProject,addImport,serialize,loadProject,count,reconcile,fingerprint,timestamp,withWorkflowContext,validatePeriod,projectPeriod,inWindow};
});
