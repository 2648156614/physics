document.addEventListener('DOMContentLoaded',()=>{
 const node=document.getElementById('personal-attempt-chart');
 const payload=document.getElementById('personal-attempt-data');
 if(!node||!payload)return;
 const data=JSON.parse(payload.textContent||'[]');
 if(!data.length){node.textContent='暂无计算题提交记录';node.style.height='90px';return;}
 if(typeof echarts==='undefined'){node.textContent='图表资源未加载，请刷新页面。';return;}
 const chart=echarts.init(node);
 chart.setOption({animation:false,tooltip:{trigger:'item',renderMode:'richText',formatter:'{b}\n提交次数：{c}\n占比：{d}%'},legend:{type:'scroll',bottom:0},series:[{name:'个人计算题提交次数占比',type:'pie',radius:['40%','65%'],center:['50%','43%'],avoidLabelOverlap:true,stillShowZeroSum:false,label:{formatter:'{d}%'},data}]});
 if(typeof ResizeObserver!=='undefined')new ResizeObserver(()=>chart.resize()).observe(node);
 else window.addEventListener('resize',()=>chart.resize());
});
