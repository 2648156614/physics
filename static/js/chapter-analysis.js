document.querySelectorAll('[data-chapter-analysis]').forEach(root=>{
 const overview=root.querySelector('[data-chapter-overview]');
 const panels=Array.from(root.querySelectorAll('[data-chapter-detail]'));
 const cards=Array.from(root.querySelectorAll('[data-open-chapter]'));
 let previous=null;
 function show(index){
  const panel=panels.find(p=>p.dataset.chapterDetail===String(index));if(!panel)return;
  overview.hidden=true;panels.forEach(p=>p.hidden=p!==panel);
  panel.querySelector('[data-detail-heading]').focus({preventScroll:true});
 }
 root.addEventListener('click',event=>{
  const card=event.target.closest('[data-open-chapter]');
  if(card){previous=card;show(card.dataset.openChapter);return;}
  if(event.target.closest('[data-chapter-back]')){panels.forEach(p=>p.hidden=true);overview.hidden=false;(previous||cards[0]||root.querySelector('[data-chapter-heading]')).focus({preventScroll:true});}
 });
 root.addEventListener('change',event=>{if(event.target.matches('[data-chapter-select]'))show(event.target.value);});
});
