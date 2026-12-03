export type SupervisorCenterLocale='zh-CN'|'en';
const messages={
  label:['总管','Coordinator'],ask:['问总管','Ask coordinator'],tasks:['任务','Tasks'],all:['所有任务','All tasks'],
  originalQuestion:['原问题','Original question'],recentDiscussion:['最近讨论','Recent discussion'],
  discussionHistory:['总管讨论记录','Coordinator discussion history'],historyEarlier:['更早记录','Earlier messages'],historyLoading:['读取中…','Reading…'],historyReadAgain:['重新读取记录','Read messages again'],historyRetry:['重试读取','Try reading again'],
  historyChanged:['有新记录，当前阅读保持不变。','New records are available. Your reading position is kept.'],
  historyUnavailable:['暂时无法读取更早记录，当前输入仍保留。','Earlier messages could not be read. Your input is kept.'],
  historyWindow:['正在查看较早记录。','Viewing earlier messages.'],
  searchHistory:['查找历史对话','Find past discussion'],searchWords:['关键词','Words to find'],searchEarlier:['继续查找更早记录','Search earlier records'],
  searchCoverage:['仅查找已保存的文字；每次最多读取24条记录，不调用模型。','Searches saved text only, up to 24 records per action, without a model call.'],
  searchScanned:['已查 {scanned}/{total} 条，匹配 {matches} 条','Searched {scanned}/{total} records; {matches} matched'],
  searchWindow:['仅显示最近一批匹配项；原记录仍保留。','Showing the latest matching window; original records are kept.'],
  continueDiscussion:['继续这段对话','Continue this discussion'],discussionUnavailable:['这段原对话暂未核对，当前输入仍保留。','This original discussion could not be verified. Your input is kept.'],
  refresh:['重新读取','Read again'],keepDraft:['保留当前输入','Keep my input'],readDraft:['读取已保存稿','Use saved draft'],
  draftConflict:['草稿已在另一处更新，当前输入仍保留。','The draft changed elsewhere. Your input is kept.'],
  draftUnavailable:['暂时无法保存总管草稿，当前输入仍保留。','The coordinator draft could not be saved. Your input is kept.'],
  storageFull:['总管记录已满，当前输入已保留。','Coordinator history is full. Your input is kept.'],
  askStorageFull:['尚未发送，记录空间不足。输入已保留，可缩短问题或释放空间后再次发送。','Not sent because record space is low. Your input is kept. Shorten the question or free space, then send again.'],
  draftSaveUnknown:['草稿保存待核对，当前输入已保留。','Draft saving needs checking. Your input is kept.'],
  checkDraftSave:['核查保存状态','Check saved draft'],retryDraftSave:['重试保存','Retry saving'],
  readUnavailable:['总管暂不可读，当前输入仍保留。','The coordinator is unavailable. Your input is kept.'],
  close:['收起总管','Close coordinator'],pause:['暂停状态轮换','Pause status rotation'],resume:['继续状态轮换','Resume status rotation'],
  send:['发送','Send'],continue:['在对话中继续','Continue in chat'],local:['任务状态','Task status'],
  retained:['问题已保留，请先连接模型。','Your question is kept. Connect a model first.'],
  unknown:['答复结果待核对，问题已保留。','The reply needs checking. Your question is kept.'],
  rejected:['此次未发送，问题已保留。','This question was not sent. Your text is kept.'],
  pending:['正在回复','Replying'],noTasks:['暂无进行中的任务','No active tasks'],initial:['等待首次观察','Waiting for the first observation'],
  inspect:['核查原操作','Check original operation'],configure:['连接模型','Connect a model'],
  noAnswer:['暂无可读取的答复','No readable reply yet'],
  abridged:['显示答复摘要，完整内容保留在原操作。','Reply excerpt; the complete reply remains in the original operation.'],
  unavailable:['任务状态暂不可读','Task status is unavailable'],disabled:['监督已关闭','Monitoring is off'],closed:['监督已停止','Monitoring has stopped'],
  partial:['部分状态待核对','Some task states need checking'],last:['上次观察','Last observed'],
  running:['运行中','Running'],attention:['待处理','Needs attention'],recent:['最近结束','Recently ended'],returned:['已返回','Returned'],
  RUNNING:['运行中','Running'],WAITING_USER:['等你回复','Waiting for you'],PERMISSION:['等待授权','Waiting for permission'],
  EXECUTION_RETURNED:['执行已返回','Execution returned'],EXECUTION_ERROR:['执行报错','Execution error'],TIMED_OUT:['超时待核查','Timeout needs checking'],
  CANCEL_REQUESTED:['正在取消','Cancellation requested'],CANCELLED:['已取消','Cancelled'],NEEDS_CHECK:['需核查','Needs checking'],
  STATION_STARTING:['工位启动中','Starting station'],STATION_RUNNING:['工位执行中','Station working'],
  STATION_WAITING_FOR_DISPATCH:['等待派发','Waiting for dispatch'],STATION_RECONNECTING:['工位重连中','Reconnecting station'],
  STATION_PAUSING:['工位暂停中','Pausing station'],STATION_PAUSED:['工位已暂停','Station paused'],
  STATION_STOPPED:['主控已停止联调','Controller stopped the run'],
  STATION_FINISHED:['代理已结束','Worker finished'],STATION_FAILED:['工位退出异常','Station worker failed'],
  STATION_EXIT_UNCONFIRMED:['工位退出待核对','Station exit needs checking'],
  station:['联调工位','Bench station'],stationReport:['联调结论请在原报告核对。','Check the original bench report for the verdict.'],
  stationsWaiting:['{count} 个工位等待派发','{count} waiting for dispatch'],
  stationsReconnecting:['{count} 个工位重连中','{count} reconnecting'],
  attentionShort:['待处理','to review'],dispatchShort:['等待派发','waiting'],reconnectShort:['重连中','reconnecting'],runningShort:['运行中','running'],
  stale:['观察已过期','Observation is stale'],restart:['重启后待核查','Check after restart'],
  stationRestart:['重启后待核对','Check after restart'],stationStale:['观察过期待核对','Stale observation needs checking'],
  stationPrevious:['上次观察 · {status}','Last observed · {status}'],
  summary:['{running} 项运行中 · {attention} 项待处理 · {recent} 项最近结束','{running} running · {attention} need attention · {recent} recently ended'],
  filtered:['{count} 项{status}','{count} {status}'],emptyFilter:['没有{status}的任务记录','No recorded tasks are {status}'],
  taskCount:['{count} 项任务','{count} tasks'],open:['查看任务：{name}','Open task: {name}'],
  validation:['验证失败','Validation failed'],observed:['观察时间：{time}','Observed at {time}'],
} as const;
export type SupervisorCenterMessage=keyof typeof messages;
export function centerText(locale:SupervisorCenterLocale,key:SupervisorCenterMessage,values:Record<string,string|number>={}){
  return (messages[key][locale==='en'?1:0] as string).replace(/\{(\w+)\}/g,(marker,name)=>Object.hasOwn(values,name)?String(values[name]):marker);
}
export function stationTaskCopy(task:{key:{kind:string};label:string;source_status:string},locale:SupervisorCenterLocale){
  if(task.key.kind!=='station_worker')return;
  const source=task.source_status;
  const status=source.startsWith('STATION_')&&Object.hasOwn(messages,source)?centerText(locale,source as SupervisorCenterMessage):undefined;
  return {label:task.label.replace(/^联调工位(?= [AB] · [a-f0-9]{8}$)/u,centerText(locale,'station')),status,
    terminal:['STATION_PAUSED','STATION_STOPPED','STATION_FINISHED','STATION_FAILED'].includes(source)};
}

export function stationObservationCopy(status:string,observation:string|undefined,locale:SupervisorCenterLocale){
  const reason=observation==='NEEDS_CHECK_AFTER_RESTART'?'stationRestart':observation==='STALE'?'stationStale':undefined;
  return reason?{primary:centerText(locale,reason),previous:centerText(locale,'stationPrevious',{status})}:{primary:status,previous:undefined};
}
