import test from 'node:test'
import assert from 'node:assert/strict'
import { MASK, newTask, readConfig, configPayload, configIssue, groupRows, rowState, canPublish, numbered, byteSize } from '../src/organizer.mjs'

const task = {...newTask(), name:'讲座', source:'/in', target:'/out'}
test('directory cards distinguish never scanned, empty, completed and stale snapshots', async () => {
  const { directorySummary } = await import('../src/organizer.mjs')
  assert.equal(directorySummary(null).label,'未扫描')
  assert.equal(directorySummary({counts:{}}).label,'无可整理项目')
  assert.deepEqual(directorySummary({counts:{done:2,duplicate_done:1,pending:0}}),
    {label:'全部已整理',detail:'已整理 2 · 重复已登记 1',complete:true})
  assert.equal(directorySummary({stale:true,counts:{done:2}}).label,'待复查')
  assert.equal(directorySummary({counts:{done:2,unassigned:1}}).complete,false)
})
test('task round trip keeps options and normalizes extension input', () => {
  const original = {tasks:[{...task, extensions:['.dat','.mkv'], art_locked:true}], ai_key:MASK, ai_url:'https://art.example/v1', ai_model:'m',order_ai_url:'',order_ai_model:'',order_ai_key:''}
  const draft = readConfig(original)
  draft.tasks[0].extensions = 'DAT, .MKV，dat'
  assert.deepEqual(configPayload(draft), original)
  assert.notEqual(newTask().id, newTask().id)
  assert.throws(() => readConfig({tasks:'bad'}))
})
test('changing the provider cannot reuse a saved credential silently', () => {
  const config = {tasks:[{...task,art:'ai',ai_theme:'主题'}], ai_url:'https://new.example/v1',ai_model:'m',ai_key:MASK}
  assert.equal(configIssue(config, 'https://old.example/v1').field,'ai_key')
  assert.equal(configIssue({...config,ai_key:''}, 'https://old.example/v1'),null)
})
test('groups seasons without mixing similarly named shows, supports four-digit episodes', () => {
  const rows = [{show:'A',season:2,episode:1000,status:'ready'}, {show:'A',season:1,episode:7,status:'review'}, {show:'B',season:2,status:'existing'}]
  const groups = groupRows(rows)
  assert.equal(groups.length,2)
  assert.deepEqual(groups[0].seasons.map(s=>s.number),[1,2])
  assert.equal(numbered(rows[0]),'S02E1000')
  assert.equal(rowState(rows[1]).label,'待确认')
  assert.equal(canPublish(rows[0]),true)
  assert.equal(canPublish(rows[1]),false)
  assert.equal(byteSize(1536),'1.5 KiB')
})
test('only reviewed ready and published rows can enter execution; unnumbered rows have a neutral label', () => {
  assert.equal(canPublish({status:'existing'}), true)
  assert.equal(canPublish({status:'skipped'}), false)
  assert.equal(numbered({season:0,episode:0}),'待分配')
  assert.equal(numbered({season:0,episode:5}),'S00E05')
})

test('show headers count every nonzero row state across episodes and standalone files', async () => {
  const { previewRows } = await import('../src/organizer.mjs')
  const rows = ['existing','conflict','skipped','missing','ready','duplicate','duplicate'].map(
    (status,i) => ({show:'甲', season:i % 2, status, ...(status === 'duplicate' && {duplicate_registered:i === 5})}))
  const groups = groupRows(previewRows({rows,standalone_files:[{show:'甲',season:null,status:'existing'}]}))
  const [show] = groups
  assert.equal(show.count,8)
  assert.deepEqual(Object.fromEntries((show.states ?? []).map(s => [s.label,s.count])), {
    已整理:2, 冲突:1, 已跳过:1, 源文件缺失:1, 待整理:1, 重复已登记:1, 重复待登记:1,
  })
  assert.equal(show.complete,false)
})

test('only fully handled shows turn green, including registered duplicates and standalone-only shows', () => {
  const done = [{show:'甲',status:'existing'},{show:'甲',status:'duplicate',duplicate_registered:true}]
  const rows = [...done,{show:'乙',status:'unchanged',isStandalone:true}]
  assert.deepEqual(groupRows(rows).map(show => show.complete),[true,true])
  for (const pending of [{status:'duplicate'}, {status:'duplicate',duplicate_registered:true,duplicate_blocked:true},
    {status:'skipped'}, {status:'existing',retry_reason:'补附件'}, {status:'error'}, {status:'future'}]) {
    assert.equal(groupRows([...done,{show:'甲',...pending}])[0].complete,false)
  }
})
test('config rejects overlapping output paths before submitting to the host', () => {
  const changed = {...task,id:'2',source:'/other',target:'/in/unit'}
  assert.equal(configIssue({tasks:[task,changed]},'').id, '2')
  assert.equal(configIssue({tasks:[{...task,target:'/in/../'}]},'').field, 'target')
  assert.equal(configIssue({tasks:[{...task,target:'/inextra'}]},''), null)
})

test('job summary keeps video counters and includes numeric attachment counters', async () => {
  const { resultSummary } = await import('../src/organizer.mjs')
  assert.equal(resultSummary({written:2, existing:1}), '已写入 2 · 已存在 1')
  assert.equal(resultSummary({written:2, attachments_planned:4, attachments_written:2, attachments_existing:1, attachments_failed:1, unassigned_attachments:[{rel:'notes.pdf', reason:'未匹配'}]}),
    '已写入 2 · 附件计划 4 · 附件已写入 2 · 附件已存在 1 · 附件失败 1')
  assert.equal(resultSummary({attachments_failed:0, attachments_written:'2'}), '附件失败 0')
  assert.equal(resultSummary(undefined), '')
})

test('only AI tasks need a shared image service and valid task AI settings', () => {
  const provider = {ai_url:'https://art.example/v1',ai_model:'m',ai_key:MASK}
  const local = {...task,ai_limit:-1}
  assert.equal(configIssue({tasks:[local],ai_url:'',ai_model:'',ai_key:''}, ''), null)
  const ai = {...task,art:'ai',ai_theme:'主题'}
  assert.equal(configIssue({tasks:[ai],ai_url:'',ai_model:'',ai_key:''}, '').field, 'ai_url')
  assert.equal(configIssue({tasks:[ai],...provider,ai_model:''}, provider.ai_url).field, 'ai_model')
  assert.equal(configIssue({tasks:[ai],...provider}, provider.ai_url), null)
  assert.equal(configIssue({tasks:[{...ai,ai_theme:'  '}],...provider},provider.ai_url).field,'ai_theme')
  assert.equal(configIssue({tasks:[{...ai,ai_limit:-1}],...provider},provider.ai_url).field,'ai_limit')
})

test('local-only payload keeps the saved service even after the AI draft was edited', () => {
  const saved = {ai_url:'https://old.example/v1',ai_model:'old',ai_key:MASK,order_ai_url:'',order_ai_model:'',order_ai_key:''}
  const draft = {tasks:[task],ai_url:'https://new.example/v1',ai_model:'new',ai_key:''}
  assert.deepEqual(configPayload(draft,saved),{...saved,tasks:[{...task,extensions:[]}]})
  const activeAI = {...draft,tasks:[{...task,art:'ai'}]}
  assert.equal(configPayload(activeAI,saved).ai_url,draft.ai_url)
})

test('local cover refresh keeps the selected task, show or season scope', async () => {
  const { coverRefreshScope } = await import('../src/organizer.mjs')
  assert.deepEqual(coverRefreshScope('', ''), {})
  assert.deepEqual(coverRefreshScope(' 小学奥数 ', ''), {show:'小学奥数'})
  assert.deepEqual(coverRefreshScope('小学奥数', 0), {show:'小学奥数',season:0})
  assert.deepEqual(coverRefreshScope('小学奥数', 2), {show:'小学奥数',season:2})
  assert.equal(coverRefreshScope('', 2), null)
  assert.equal(coverRefreshScope('小学奥数', -1), null)
  assert.equal(coverRefreshScope('小学奥数', 1.5), null)
})

test('ordering is rules by default and has an independent masked text model service', () => {
  const { ordering, ...oldTask } = task
  const legacy = readConfig({tasks:[{...oldTask,extensions:[]}],ai_url:'https://img.example/v1',ai_model:'img',ai_key:'secret'})
  assert.equal(newTask().ordering,'rules')
  assert.equal(legacy.tasks[0].ordering,'rules')
  const config = readConfig({tasks:[{...task,extensions:[],ordering:'ai'}],ai_url:'https://img.example/v1',ai_model:'img',ai_key:'image-secret',order_ai_url:'https://text.example/v1',order_ai_model:'text',order_ai_key:'order-secret'})
  assert.equal(config.order_ai_key,MASK)
  assert.equal(config.ai_key,MASK)
  assert.equal(configIssue(config,config.ai_url,config.order_ai_url),null)
  assert.equal(configIssue({...config,order_ai_url:''},config.ai_url,config.order_ai_url).field,'order_ai_url')
  assert.equal(configIssue({...config,order_ai_model:''},config.ai_url,config.order_ai_url).field,'order_ai_model')
  assert.equal(configIssue({...config,order_ai_url:'https://new.example/v1'},config.ai_url,config.order_ai_url).field,'order_ai_key')
  assert.equal(configIssue({...config,order_ai_key:'',order_ai_url:'https://new.example/v1'},config.ai_url,config.order_ai_url),null)
  const draft = {...config,tasks:[{...config.tasks[0],ordering:'rules'}],order_ai_url:'https://new.example/v1',order_ai_model:'new',order_ai_key:''}
  assert.equal(configIssue(draft,config.ai_url,config.order_ai_url),null)
  const saved = configPayload(draft,config)
  assert.equal(saved.order_ai_url,config.order_ai_url)
  assert.equal(saved.order_ai_model,config.order_ai_model)
  assert.equal(saved.order_ai_key,MASK)
  assert.equal(saved.ai_url,config.ai_url)
  assert.equal(legacy.order_ai_url,'')
  assert.equal(legacy.order_ai_key,'')
})

test('mapping query preserves all file types and the special season zero', async () => {
  const { mappingQuery } = await import('../src/organizer.mjs')
  assert.deepEqual(mappingQuery('task',{},1,50),{task_id:'task',page:1,page_size:50})
  assert.deepEqual(mappingQuery('task',{show:'课程',season:0,kind:'attachment',query:' 资料.pdf '},2,100),
    {task_id:'task',page:2,page_size:100,show:'课程',season:0,kind:'attachment',query:'资料.pdf'})
  assert.deepEqual(mappingQuery('task',{show:'',season:'',kind:'',query:' '}),{task_id:'task',page:1,page_size:50})
})

test('mapping display never presents an associated video as the actual source', async () => {
  const { mappingPaths } = await import('../src/organizer.mjs')
  const roots = {source_root:'/source/',target_root:'/target'}
  assert.deepEqual(mappingPaths({source_kind:'exact',source_root:'/historical',owner_root:'/historical-owner',source_rel:'原始/讲义.pdf',owner_rel:'原始/第1课.mp4',dest:'课程/讲义.pdf'},roots),
    {source:'/historical/原始/讲义.pdf',owner:'/historical-owner/原始/第1课.mp4',target:'/target/课程/讲义.pdf',relation:'已记录源文件',sourceNote:'',ownerNote:''})
  assert.deepEqual(mappingPaths({source_kind:'related',source_rel:'原始/第1课.mp4',owner_rel:'原始/第1课.mp4',dest:'课程/第1课.nfo'},roots),
    {source:'',owner:'/source/原始/第1课.mp4',target:'/target/课程/第1课.nfo',relation:'关联视频（非直接来源）',sourceNote:'',ownerNote:'关联视频源目录按当前任务推算'})
  assert.deepEqual(mappingPaths({source_kind:'inferred',source_rel:'字幕.srt',dest:'课程/字幕.srt'},roots),
    {source:'/source/字幕.srt',owner:'',target:'/target/课程/字幕.srt',relation:'推测源文件（未确认）',sourceNote:'源目录按当前任务推算',ownerNote:''})
  assert.deepEqual(mappingPaths({source_kind:'none',dest:'课程/poster.jpg'},roots),
    {source:'',owner:'',target:'/target/课程/poster.jpg',relation:'未记录来源或生成文件',sourceNote:'',ownerNote:''})
})

test('historical mapping roots are preferred independently and unknown roots are labeled', async () => {
  const { mappingPaths } = await import('../src/organizer.mjs')
  const row = {source_kind:'exact',source_rel:'讲义.pdf',owner_rel:'视频.mp4',dest:'目录/讲义.pdf'}
  const roots = {source_root:'/current',target_root:'/target'}
  assert.deepEqual(mappingPaths(row,roots),{source:'/current/讲义.pdf',owner:'/current/视频.mp4',target:'/target/目录/讲义.pdf',
    relation:'已登记相对路径',sourceNote:'源目录按当前任务推算',ownerNote:'关联视频源目录按当前任务推算'})
  const paths = mappingPaths({...row,source_root:'/recorded-source'},roots)
  assert.equal(paths.source,'/recorded-source/讲义.pdf')
  assert.equal(paths.owner,'/current/视频.mp4')
  assert.equal(paths.sourceNote,'')
  assert.equal(paths.ownerNote,'关联视频源目录按当前任务推算')
  const inferred = mappingPaths({...row,source_kind:'inferred',source_root:'/recorded',owner_root:'/owner'},roots)
  assert.equal(inferred.relation,'推测源文件（未确认）')
  assert.equal(inferred.source,'/recorded/讲义.pdf')
  assert.equal(inferred.owner,'/owner/视频.mp4')
  assert.equal(inferred.sourceNote,'')
  assert.equal(inferred.ownerNote,'')
  const unknown = mappingPaths(row,{target_root:'/target'})
  assert.equal(unknown.source,'讲义.pdf')
  assert.equal(unknown.sourceNote,'历史源目录未记录')
})

test('execution counts include only scoped publishable standalone files and preserve episode scope', async () => {
  const { executionCounts } = await import('../src/organizer.mjs')
  const preview = {rows:[
    {show:'A',season:0,episode:1,status:'ready'},
    {show:'A',season:0,episode:2,status:'existing'},
    {show:'A',season:1,episode:1,status:'review'},
  ],standalone_files:[
    {show:'A',season:null,status:'ready'},
    {show:'A',season:0,status:'existing'},
    {show:'A',season:1,status:'ready'},
    {show:'B',season:2,status:'ready'},
    {show:'B',season:2,status:'review'},
  ]}
  assert.deepEqual(executionCounts(preview),{count:4,existing:2,standaloneCount:3,standaloneExisting:1,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
  assert.deepEqual(executionCounts(preview,{show:'A'}),{count:3,existing:2,standaloneCount:2,standaloneExisting:1,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
  assert.deepEqual(executionCounts(preview,{show:'A',season:0}),{count:1,existing:2,standaloneCount:0,standaloneExisting:1,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
  assert.deepEqual(executionCounts(preview,{show:'A',season:0,episode:1}),{count:1,existing:0,standaloneCount:0,standaloneExisting:0,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
  assert.deepEqual(executionCounts({rows:[],standalone_files:[{show:'B',season:null,status:'ready'}]}),{count:1,existing:0,standaloneCount:1,standaloneExisting:0,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
  assert.deepEqual(executionCounts({rows:preview.rows}),{count:1,existing:1,standaloneCount:0,standaloneExisting:0,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:0})
})

test('standalone publication counters and mapping type are distinct from episode attachments', async () => {
  const { resultSummary, mappingKinds, previewRows } = await import('../src/organizer.mjs')
  assert.equal(mappingKinds.standalone,'独立资料')
  assert.equal(resultSummary({attachments_written:1,standalone_planned:3,standalone_written:1,standalone_existing:1,standalone_failed:1}),
    '附件已写入 1 · 独立资料计划 3 · 独立资料已写入 1 · 独立资料已存在 1 · 独立资料失败 1')
  const standalone={rel:'讲义.pdf',show:'B',season:null,status:'ready'}
  const video={rel:'视频.mp4',show:'A',season:1,episode:1,status:'ready'}
  const rows=previewRows({rows:[video],standalone_files:[standalone]})
  assert.equal(rows[0],video)
  assert.deepEqual(rows[1],{...standalone,isStandalone:true})
  assert.equal(standalone.isStandalone,undefined)
  assert.deepEqual(previewRows({rows:[video]}),[video])
})

test('retry preview uses a distinct route and always disables renumbering', async () => {
  const { previewRequest, runKinds } = await import('../src/organizer.mjs')
  assert.equal(previewRequest('t1',{source_dir:'课 A'}).payload.source_dir,'课 A')
  assert.equal(previewRequest('t1',{source_dir:'课 A'},true).payload.source_dir,'课 A')
  assert.deepEqual(previewRequest('t1',{},true),{route:'retry_preview',payload:{task_id:'t1',overrides:{},reorder:false}})
  const overrides={'旧视频.mp4':{show:'课程',season:1,episode:2,skip:false,accept:true}}
  assert.deepEqual(previewRequest('t1',{overrides,reorder:true},true),{route:'retry_preview',payload:{task_id:'t1',overrides,reorder:false}})
  assert.deepEqual(previewRequest('t1',{overrides,reorder:true}),{route:'preview',payload:{task_id:'t1',overrides,reorder:true}})
  assert.equal(runKinds.retry_preview,'重试预览')
})

test('accepting a manual edit explicitly clears prior skip', async () => {
  const { editOverride } = await import('../src/organizer.mjs')
  assert.deepEqual(editOverride({show:' 课程 ',season:'0',episode:'2',skip:false}),{show:'课程',season:0,episode:2,skip:false,accept:true})
  assert.deepEqual(editOverride({skip:true}),{skip:true})
})

test('artwork selection permits the whole task, confirmed show and season zero only', async () => {
  const { artworkScope } = await import('../src/organizer.mjs')
  const confirmed = {show:'A',shows:[{show:'A',count:20},{show:'B',count:7}],seasons:[{season:0,count:2},{season:2,count:18}]}
  assert.deepEqual(artworkScope('','',null),{})
  assert.equal(artworkScope('',0,confirmed),null)
  assert.deepEqual(artworkScope('A','',confirmed),{show:'A'})
  assert.deepEqual(artworkScope('A',0,confirmed),{show:'A',season:0})
  assert.deepEqual(artworkScope('A',2,confirmed),{show:'A',season:2})
  assert.equal(artworkScope('A',3,confirmed),null)
  assert.equal(artworkScope('A',null,confirmed),null)
  assert.equal(artworkScope('B',0,confirmed),null)
  assert.equal(artworkScope('B','',confirmed),null)
  assert.equal(artworkScope('C','',{...confirmed,show:'C'}),null)
  assert.deepEqual(artworkScope('B','',{...confirmed,show:'B',seasons:[]}),{show:'B'})
})

test('artwork lookup requests only registered media rows and media facets', async () => {
  const { artworkQuery } = await import('../src/organizer.mjs')
  assert.deepEqual(artworkQuery('t1'),{task_id:'t1',page:1,page_size:1,kind:'media',facet_kind:'media'})
  assert.deepEqual(artworkQuery('t1','甲剧'),{task_id:'t1',page:1,page_size:1,show:'甲剧',kind:'media',facet_kind:'media'})
})

test('snapshot notice identifies stale committed data and formats timestamps locally', async () => {
  const { snapshotNotice } = await import('../src/organizer.mjs')
  const stamp = '2026-12-08T08:09:10Z'
  const local = new Date(stamp).toLocaleString('zh-CN',{hour12:false})
  assert.deepEqual(snapshotNotice({stale:true,snapshot_at:stamp}),
    {stale:true,text:'整理清单正在写入；当前为 '+local+' 的最近已提交快照，刷新可获取新记录。'})
  assert.deepEqual(snapshotNotice({stale:false,snapshot_at:stamp}),
    {stale:false,text:'快照读取时间 '+local})
  assert.deepEqual(snapshotNotice({stale:true,snapshot_at:'invalid'}),
    {stale:true,text:'整理清单正在写入；当前为最近已提交快照，刷新可获取新记录。'})
  assert.equal(snapshotNotice({pending:true}),null)
  assert.equal(snapshotNotice({stale:false,snapshot_at:'invalid'}),null)
})

test('poster reads and writes have independent guards', async () => {
  const { posterMutationBlocked } = await import('../src/organizer.mjs')
  assert.equal(posterMutationBlocked({snapshot:{},readFailed:false}),false)
  assert.equal(posterMutationBlocked({snapshot:{read_only:false,stale:false},readFailed:false}),false)
  for (const context of [
    {busy:true}, {locked:true}, {contextReadOnly:true}, {readFailed:true},
    {snapshot:{read_only:true}},{snapshot:{stale:true}},
  ]) assert.equal(posterMutationBlocked({snapshot:{},readFailed:false,...context}),true)
})

test('fanart lookup is show-only and cannot become a mutation target', async () => {
  const { fanartTarget, posterMutationBlocked } = await import('../src/organizer.mjs')
  const confirmed={show:'小学奥数',shows:[{show:'小学奥数',count:10}],seasons:[{season:1,count:10}]}
  assert.deepEqual(fanartTarget('小学奥数',confirmed),{show:'小学奥数',image_kind:'fanart'})
  assert.equal(fanartTarget('',confirmed),null)
  assert.equal(fanartTarget('其他剧',confirmed),null)
  assert.equal(fanartTarget('小学奥数',null),null)
  assert.equal(posterMutationBlocked({imageKind:'fanart',snapshot:{read_only:false,stale:false},readFailed:false}),true)
  assert.equal(posterMutationBlocked({imageKind:'fanart',snapshot:{},readFailed:false}),true)
  assert.equal(posterMutationBlocked({imageKind:'poster',snapshot:{},readFailed:false}),false)
})

test('duplicates count separately, pending registrations may execute and registered ones do not', async () => {
  const { executionCounts, rowState, canPublish, resultSummary, mappingKinds } = await import('../src/organizer.mjs')
  const pending={show:'A',season:0,episode:1,status:'duplicate',duplicate_registered:false}
  const registered={...pending,duplicate_registered:true}
  assert.equal(canPublish(pending),true)
  assert.equal(canPublish(registered),false)
  assert.equal(canPublish({status:'duplicate'}),false)
  assert.deepEqual(rowState(pending),{label:'重复待登记',category:'duplicate'})
  assert.deepEqual(rowState(registered),{label:'重复已登记',category:'duplicate'})
  const preview={rows:[{show:'A',season:0,episode:1,status:'ready'},pending,registered,{...pending,show:'B',season:2}],standalone_files:[{show:'A',season:0,status:'ready'}]}
  assert.deepEqual(executionCounts(preview,{show:'A',season:0}),{count:2,existing:0,standaloneCount:1,standaloneExisting:0,duplicatePending:1,duplicateRegistered:1,duplicateBlocked:0})
  assert.deepEqual(executionCounts({rows:[pending,registered]}),{count:0,existing:0,standaloneCount:0,standaloneExisting:0,duplicatePending:1,duplicateRegistered:1,duplicateBlocked:0})
  assert.equal(mappingKinds.duplicate,'重复忽略')
  assert.equal(resultSummary({duplicates_planned:3,duplicates_recorded:1,duplicates_existing:1,duplicates_failed:1}),
    '重复计划 3 · 重复已登记 1 · 重复已有 1 · 重复登记失败 1')
})

test('invalid duplicate mappings never show a current published target', async () => {
  const { mappingPaths } = await import('../src/organizer.mjs')
  const row={kind:'duplicate',source_kind:'exact',source_root:'/source',source_rel:'copy.mp4',owner_root:'/source',owner_rel:'original.mp4',dest:'A/Season 01/S01E01.mp4',canonical_dest:'A/Season 02/S02E01.mp4'}
  const roots={source_root:'/source',target_root:'/target'}
  const valid=mappingPaths({...row,duplicate_valid:true},roots)
  assert.equal(valid.source,'/source/copy.mp4')
  assert.equal(valid.owner,'/source/original.mp4')
  assert.equal(valid.target,'/target/A/Season 01/S01E01.mp4')
  assert.equal(valid.canonicalTarget,'/target/A/Season 02/S02E01.mp4')
  for (const invalid of [false,undefined]) {
    const paths=mappingPaths({...row,duplicate_valid:invalid},roots)
    assert.equal(paths.target,'')
    assert.equal(paths.canonicalTarget,'/target/A/Season 02/S02E01.mp4')
  }
})

test('blocked duplicate is review-only, not executable or pending registration', async () => {
  const { executionCounts, rowState, canPublish, rowNeedsReview } = await import('../src/organizer.mjs')
  const blocked={show:'A',season:1,episode:2,status:'duplicate',duplicate_registered:false,duplicate_blocked:true,duplicate_canonical_status:'conflict'}
  assert.equal(canPublish(blocked),false)
  assert.deepEqual(rowState(blocked),{label:'重复待核对',category:'duplicate'})
  assert.equal(rowNeedsReview(blocked),true)
  assert.equal(rowNeedsReview({...blocked,duplicate_blocked:false}),false)
  assert.equal(rowNeedsReview({status:'review'}),true)
  assert.deepEqual(executionCounts({rows:[blocked]}),{count:0,existing:0,standaloneCount:0,standaloneExisting:0,duplicatePending:0,duplicateRegistered:0,duplicateBlocked:1})
})

test('strict AI blocks full execution scopes regardless of visible filters, but leaves other scopes usable', async () => {
  const { aiReviewBlockers } = await import('../src/organizer.mjs')
  const hidden={show:'A',season:0,episode:1,status:'missing',ai_unresolved:true}
  const duplicate={show:'A',season:2,episode:2,status:'duplicate',duplicate_blocked:true,ai_unresolved:true}
  const skip={show:'A',season:2,episode:3,status:'skipped',decision:{skip:true}}
  const resolved={show:'B',season:1,episode:1,status:'ready',ai_reviewed:true}
  const standalone={show:'B',season:null,status:'conflict',ai_unresolved:true,rel:'doc.pdf'}
  const preview={ai_review_required:true,rows:[hidden,duplicate,skip,resolved],standalone_files:[standalone]}
  assert.equal(aiReviewBlockers(preview).length,3)
  assert.deepEqual(aiReviewBlockers(preview,{show:'A'}),[hidden,duplicate])
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:0}),[hidden])
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:2,episode:2}),[duplicate])
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:2,episode:3}),[])
  assert.equal(aiReviewBlockers(preview,{show:'B'}).length,1)
  assert.deepEqual(aiReviewBlockers(preview,{show:'B',season:1}),[])
  assert.deepEqual(aiReviewBlockers({...preview,ai_review_required:false}),[])
  assert.deepEqual(aiReviewBlockers({rows:[hidden]}),[])
  assert.deepEqual(aiReviewBlockers(null),[])
})

test('unknown AI review scope blocks all relevant seasons or shows, never acknowledged skips', async () => {
  const { aiReviewBlockers, aiReviewFilter } = await import('../src/organizer.mjs')
  const unknownSeason={show:'A',season:0,status:'skipped',ai_unresolved:true,ai_scope_unknown:true}
  const knownZero={show:'A',season:0,status:'conflict',ai_unresolved:true}
  const unknownShow={show:'',season:0,status:'skipped',ai_unresolved:true,ai_scope_unknown:true}
  const acknowledged={show:'A',season:0,status:'skipped',ai_unresolved:false,ai_scope_unknown:true,ai_acknowledged:true}
  const preview={ai_review_required:true,rows:[unknownSeason,knownZero,unknownShow,acknowledged]}
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:2}),[unknownSeason,unknownShow])
  assert.deepEqual(aiReviewBlockers(preview,{show:'B',season:1}),[unknownShow])
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:2,episode:7}),[unknownSeason,unknownShow])
  assert.deepEqual(aiReviewBlockers(preview,{show:'A',season:0}),[unknownSeason,knownZero,unknownShow])
  assert.deepEqual(aiReviewFilter(preview,{show:'A',season:2}),{show:'',season:''})
  const knownShow={...preview,rows:[unknownSeason,knownZero,acknowledged]}
  assert.deepEqual(aiReviewFilter(knownShow,{show:'A',season:2}),{show:'A',season:''})
  assert.deepEqual(aiReviewFilter({...preview,rows:[knownZero]},{show:'A',season:0}),{show:'A',season:0})
  assert.deepEqual(aiReviewBlockers({...preview,ai_review_required:false},{show:'A',season:2}),[])
  const unknownEpisode={show:'A',season:2,episode:0,status:'skipped',ai_unresolved:true}
  assert.deepEqual(aiReviewBlockers({...preview,rows:[unknownEpisode]},{show:'A',season:2,episode:7}),[unknownEpisode])
  assert.deepEqual(aiReviewBlockers({...preview,rows:[unknownEpisode]},{show:'A',season:3,episode:7}),[])
})

test('optional manual episode title is validated and omitted when blank', async () => {
  const { editOverride } = await import('../src/organizer.mjs')
  const edit={show:'课程',season:5,episode:14,skip:false}
  const expected={show:'课程',season:5,episode:14,skip:false,accept:true}
  assert.deepEqual(editOverride({...edit,title:' 普希金（下） '}),{...expected,title:'普希金（下）'})
  assert.deepEqual(editOverride({...edit,title:'   '}),expected)
  assert.deepEqual(editOverride(edit),expected)
  assert.equal(editOverride({...edit,title:'a'.repeat(513)}),null)
  assert.equal(editOverride({...edit,title:'😀'.repeat(512)}).title.length,1024)
  for (const title of ['a/b','a\\b',' . ','..','a\u0001b','a\u007fb']) assert.equal(editOverride({...edit,title}),null)
  assert.deepEqual(editOverride({...edit,skip:true,title:'a/b'}),{skip:true})
})

test('older tasks receive thirty days of backup retention and zero explicitly disables expiry', () => {
  const legacy = {...task,extensions:[]}
  delete legacy.backup_days
  const draft = readConfig({tasks:[legacy]})
  assert.equal(draft.tasks[0].backup_days,30)
  draft.tasks[0].backup_days = -1
  assert.equal(configIssue(draft,'').field,'backup_days')
  draft.tasks[0].backup_days = 0
  assert.equal(configIssue(draft,''),null)
  assert.equal(configPayload(draft).tasks[0].backup_days,0)
})

test('download notice reports the number skipped while keeping execution counts', async () => {
  const {resultSummary} = await import('../src/organizer.mjs')
  assert.match(resultSummary({written:1,downloading:3}), /未下载完成.*3/)
  assert.doesNotMatch(resultSummary({written:1}), /未下载完成/)
})

test('tasks can share or nest their output directories', () => {
  for (const target of ['/out','/out/courses']) {
    const other = {...task,id:'two',source:'/second',target}
    assert.equal(configIssue({tasks:[task,other]}, ''), null)
    assert.equal(configIssue({tasks:[other,task]}, ''), null)
  }
  assert.equal(configIssue({tasks:[task,{...task,id:'two',source:'/out/input',target:'/elsewhere'}]}, '').field,'source')
})

test('directory title warning counts Unicode characters and distinguishes digits and special characters', async () => {
  const {titleWarnings} = await import('../src/organizer.mjs')
  assert.deepEqual(titleWarnings('一'.repeat(10)),[])
  assert.equal(titleWarnings('一'.repeat(11)).length,1)
  assert.equal(titleWarnings('第１２课').length,1)
  assert.equal(titleWarnings('初级（上）').length,1)
  assert.equal(titleWarnings('课2026-上').length,2)
})

test('title dialog lists each selected source once and retains the published title', async () => {
  const {executionDirectories,reviewTitle} = await import('../src/organizer.mjs')
  const preview = {directory_names:{A:{folder:'A',current:'语言课',organized:true,previous:['语言课']},B:{folder:'B',current:'B'}},
    rows:[{rel:'A/part/1.mp4',show:'语言课',season:1},{rel:'A/part/2.mp4',show:'语言课',season:1}],
    standalone_files:[{rel:'B/notes.pdf',show:'B'}]}
  assert.deepEqual(executionDirectories(preview,{}).map(e=>e.key),['A','B'])
  const selected=executionDirectories(preview,{show:'语言课',season:1})
  assert.equal(selected.length,1)
  assert.equal(selected[0].name,'语言课')
  assert.equal(reviewTitle(selected[0]).rename,false)
  assert.equal(reviewTitle({...selected[0],name:'基础'}).rename,true)
  assert.equal(reviewTitle({...selected[0],name:' ../题'}).invalid,true)
})

test('bulk approval uses the previewed number and preserves individual decisions', async () => {
  const {previewApproval} = await import('../src/organizer.mjs')
  const row = {rel:'作文/第2段.mp4',status:'conflict',show:'作文',season:0,episode:32,can_accept_current:true,
    title:'识别标题',decision:{title:'已核实的标题'}}
  assert.deepEqual(previewApproval(row), {show:'作文',season:0,episode:32,title:'已核实的标题',skip:false,accept:true})
  assert(!('title' in previewApproval({...row, decision:undefined})))
  for (const change of [{status:'missing'},{status:'duplicate'},{isStandalone:true},{can_accept_current:false},{episode:0}]) {
    assert.equal(previewApproval({...row,...change}),null)
  }
  for (const pending of [{accept:true,title:'另外的手工标题'}, {skip:true}, {reset:true}]) {
    assert.equal(previewApproval(row,pending),null)
  }
})
