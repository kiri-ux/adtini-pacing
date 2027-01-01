/* Monthly Impressions: search, tiles, sorting, notes. root = the page, or the launcher's #pcview,
   where every id starts with "pc-" (launcher_page.js). */
(window.PageStart = window.PageStart || {}).monthly = function (root) {
  function get(id){ return root.querySelector('[id="'+id+'"],[id="pc-'+id+'"]'); }
  var page=root.querySelector('[data-page=monthly]'), t=get('mi'), q=get('mi-q'), c=get('mi-count');
  if(!t)return;  // still building
  var body=t.tBodies[0];
  var sc=get('miscroll');
  sc.addEventListener('scroll',function(){sc.classList.toggle('sideways',sc.scrollLeft>0)},{passive:true});
  body.addEventListener('click',function(e){
    var b=e.target.closest('.pen'); if(!b)return;
    var td=b.closest('td'); td.classList.add('edit');
    var a=td.querySelector('textarea'); a.focus(); a.setSelectionRange(a.value.length,a.value.length);
  });
  body.addEventListener('keydown',function(e){
    var a=e.target; if(a.tagName!=='TEXTAREA')return;
    if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();a.blur();}
    if(e.key==='Escape'){a.value=a.closest('td').querySelector('.txt').textContent;a.blur();}
  });
  body.addEventListener('focusout',function(e){
    var a=e.target; if(a.tagName!=='TEXTAREA')return;
    var td=a.closest('td'), txt=td.querySelector('.txt');
    td.classList.remove('edit');
    if(a.value===txt.textContent)return;
    txt.textContent=a.value; var nb=td.querySelector('.nb'); nb.dataset.tip=nb.textContent;
    fetch(page.dataset.noteUrl,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({month:page.dataset.month,key:a.dataset.k,body:a.value})})
      .then(function(r){if(r.ok){txt.classList.add('saved');setTimeout(function(){txt.classList.remove('saved')},1500);}else{txt.style.color='#b42318';}});
  });
  var flag='';
  function apply(){
    var s=q.value.toLowerCase(), n=0;
    for(var r of body.rows){var ta=r.querySelector('textarea'); var pc=r.querySelector('td.p');
      var ok=(!s||(r.textContent+' '+(ta?ta.value:'')).toLowerCase().indexOf(s)>-1)&&(!flag||(pc&&pc.dataset.flag===flag));
      r.style.display=ok?'':'none'; if(ok)n++;}
    c.textContent=n.toLocaleString()+' rows';
  }
  q.addEventListener('input',apply);
  root.querySelectorAll('.stile[data-flag]').forEach(function(b){
    b.addEventListener('click',function(){
      flag=flag===b.dataset.flag?'':b.dataset.flag;
      root.querySelectorAll('.stile[data-flag]').forEach(function(x){x.classList.toggle('on',x===b&&!!flag);});
      apply();
    });
  });
  t.tHead.rows[0].querySelectorAll('th').forEach(function(th,i){
    var asc=true;
    th.addEventListener('click',function(){
      var rows=[].slice.call(body.rows);
      rows.sort(function(a,b){
        var x=a.cells[i], y=b.cells[i];
        var xv=x.dataset.v!==undefined?x.dataset.v:x.textContent, yv=y.dataset.v!==undefined?y.dataset.v:y.textContent;
        var xn=parseFloat(xv), yn=parseFloat(yv);
        var r=(!isNaN(xn)&&!isNaN(yn))?xn-yn:String(xv).localeCompare(String(yv));
        return asc?r:-r;
      });
      asc=!asc; rows.forEach(function(r){body.appendChild(r);});
    });
  });
};
if (!document.getElementById('pcview')) PageStart.monthly(document);
