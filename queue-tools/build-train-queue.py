"""Builds overnight-queue.json from pillar-trains-plan.md section 3: six trains, each a depends_on chain."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import json, os, re, sys
G='libcockatrice_network/libcockatrice/network/server/remote/game/'
E=G+'effects/'
R='libcockatrice_rules/libcockatrice/rules/'
RE=R+'effects/'
OUT=sys.argv[1]
BK='overnight-queue.backup-20261215-1137.json'
COMMON=(" Unsupported forms stay refused with gaplog::recordGap. First check the current code: if a named form already works, skip it and say so in the PR. "
 "Tests use made-up faces. The slice is the whole list above: finish it end to end (rules, server resolve, undo) instead of shipping the parser alone. "
 "If part of it really cannot land, name that part (and nothing outside this slice) under a `## Next` heading in the PR body: it is queued as the next slice. Leave the heading out when nothing is left.")
items=[]
def add(train,slug,title,files,grep,spec,rules='',move='',sib=(),doc='',lines=(),deps=(),first=None):
    slug='train-'+slug
    prev=next((i['slug'] for i in reversed(items) if i['_t']==train),None)
    it=dict(slug=slug,priority=1,kind='wave',claude_model='sonnet',depends_on=([prev] if prev else [])+list(deps),
        outside_waves='pillar-trains-plan.md section 3, Train %s: %s'%(train,title),title=title,files=files,
        rules_test=rules,movecard_test=move,sibling_tests=list(sib),grep=grep,spec=spec+COMMON,_t=train)
    if doc: it.update(design_doc=doc,design_lines=list(lines))
    for k in('rules_test','movecard_test'):
        if not it[k]: del it[k]
    items.append(it)

def design(train,doc,prefix,genend,deps_by_id={},greps={}):
    L=open(doc,encoding='utf-8').read().splitlines()
    heads=[(i+1,l) for i,l in enumerate(L) if l.startswith('## ')]
    def sect(rx):
        for n,(i,h) in enumerate(heads):
            if re.search(rx,h): return [i,(heads[n+1][0]-1 if n+1<len(heads) else len(L))]
    for row in L:
        m=re.match(r'\| ('+prefix+r'-\d+) \|',row)
        if not m: continue
        c=[x.strip() for x in row.strip('|').split(' | ')]
        c[0]=c[0].strip()
        idn,name=c[0],c[1].strip('`')
        files=re.findall(r'`([^`]+)`',c[3]); tests=re.findall(r'`([^`]+)`',c[4])
        rt=[os.path.basename(t)[:-4] for t in tests if t.startswith('tests/rules/')]
        mt=[os.path.basename(t)[:-4] for t in tests if t.startswith('tests/movecard')]
        s=sect(r'^## '+idn+':')
        assert s,idn
        lines=[1,genend]+s
        if prefix=='F3' and idn!='F3-1': lines+=sect('^## Where memory')
        add(train,idn.lower()+'-'+name,'%s: %s'%(idn,name),files,greps.get(idn,name.split('-')[1]),
            "IN SCOPE: %s exactly as the attached design section says. Enables: %s. Still refused after this PR: %s. Put %s in the PR title."%(idn,c[5],c[6].rstrip(' |'),idn),
            rt[0] if rt else '',mt[0] if mt else '',rt[1:]+mt[1:],doc,lines,deps_by_id.get(idn,()))

SS=R+'script_support.cpp'
# ---- A
def a1(slug,title,files,grep,what,test): add('A','a1-'+slug,'A1: targets:none in '+title,files,grep,"IN SCOPE: "+what+" Read the untargeted Defined$ forms the server can already resolve exactly (Self, You, Remembered, TriggeredCard and the Targeted carry); the parser and the resolve handler must accept the same set. OUT OF SCOPE: other targets:none emitters, and moving code out of server_card_effects.cpp.",test+'_spec_test',test+'_test')
a1('script-support','script_support.cpp',[SS,G+'defined_resolver.cpp'],'targets:none,takesDefinedCards','the three `targets:none` sites in script_support.cpp: the counter APIs with neither ValidTgts$ nor Defined$, the zone-move and damage APIs without ValidTgts$, and Counter without ValidTgts$ (leave Counter.Defined to slice A2).','targets_none_core')
a1('attach','attach.cpp',[RE+'attach.cpp',E+'attach_handler.cpp'],'targets:none,AttachedTo','both `targets:none` sites in effects/attach.cpp.','targets_none_attach')
a1('gain-control','gain_control.cpp',[RE+'gain_control.cpp',E+'gain_control_handler.cpp'],'targets:none,GainControl','the `targets:none` site in effects/gain_control.cpp.','targets_none_gain_control')
a1('fight','fight.cpp',[RE+'fight.cpp',E+'fight_handler.cpp'],'targets:none,Fight','the `targets:none` site in effects/fight.cpp.','targets_none_fight')
a1('rearrange-top','rearrange_top.cpp',[RE+'rearrange_top.cpp'],'targets:none,RearrangeTopOfLibrary','both `targets:none` sites in effects/rearrange_top.cpp.','targets_none_rearrange')
a1('flashback-grant','flashback_grant.cpp',[RE+'flashback_grant.cpp'],'targets:none,Flashback','the `targets:none` site in effects/flashback_grant.cpp.','targets_none_flashback')
a1('target-only','target_only.cpp',[RE+'target_only.cpp',E+'target_only_handler.cpp'],'targets:none,TargetOnly','the `targets:none` site in effects/target_only.cpp.','targets_none_target_only')
NA=' Do not split server_card_effects.cpp or migrate Token, Draw, Destroy or PutCounter out of it.'
add('A','a2-counter-defined','A2: Counter.Defined and Counter.TargetType',[SS,G+'server_card_effects.cpp'],'TargetType,TriggeredSpellAbility,RememberCounteredCMC','IN SCOPE: `DB$ Counter | Defined$ ...` (the triggered spell or ability, and the parent target) and the `targets:Counter.TargetType.` forms (Spell, Activated, Triggered and their combinations) that the stack model can tell apart.'+NA,'counter_defined_target_spec_test','counter_defined_target_test')
add('A','a3-token-amount','A3: Token.TokenAmount and Mana.Amount',[SS,R+'token_effect.cpp',R+'token_effect.h',RE+'mana.cpp',E+'mana_handler.cpp',G+'server_card_effects.cpp'],'TokenAmount,expr:Mana.Amount','IN SCOPE: TokenAmount$ expressions still refused that the count evaluator can read, and `expr:Mana.Amount` for the Mana Drain shape (a delayed trigger adds mana equal to the countered spell\'s mana value).'+NA,'token_amount_spec_test','token_mana_amount_test')
add('A','a4-targets-many','A4: targets:many and Charm Pawprint',[SS,R+'target_spec.cpp',R+'target_spec.h',R+'flow_spec.cpp',RE+'gain_control.cpp',RE+'mana.cpp',G+'server_card_effects.cpp'],'targets:many,Pawprint,PickMode','IN SCOPE: the `targets:many` refusals where the API can apply to each target in turn, and Charm Pawprint$ (weighted modes whose total may not exceed the budget).'+NA,'targets_many_spec_test','targets_many_pawprint_test')
# ---- B
Z=[RE+'zone.cpp',E+'zone_handler.cpp']; ZM=[R+'zone_move_spec.cpp',R+'zone_move_spec.h']
def b(slug,title,grep,spec,test,extra=[],deps=()): add('B',slug,title,Z+extra,grep,'IN SCOPE: '+spec,test+'_spec_test',test+'_test',deps=deps)
b('b1-changezone-none-noreveal','B1: ChangeZone targets:none, NoReveal and UnlessCost','targets:none,NoReveal,UnlessCost,Hidden','the rest of B1 after PR 1348: the three `targets:none` sites in effects/zone.cpp (non-Hidden graveyard pick, non-Hidden battlefield pick, the final no-ValidTgts path), NoReveal$ on library search (Final Parting), the hand pick with UnlessCost$ (Sylvan Library), and a server resolve test for the exile pick of remembered cards that PR 1348 left out. A hidden pick must never be shown to other players.','changezone_none_noreveal',[RE+'library_search.cpp',E+'library_search_handler.cpp'],['sonnet-changezone-hidden-changetype'])
b('b2-changezone-chooser','B2: ChangeZone Chooser and DefinedPlayer','Chooser,DefinedPlayer,chooserReasons,definedPlayerReasons','the Chooser$ and DefinedPlayer$ forms still refused on ChangeZone. Only the chooser sees hidden choices.','changezone_chooser_player')
b('b3-changezone-counters-attached','B3: ChangeZone WithCounters and AttachedTo','WithCountersType,WithCountersAmount,AttachedTo','the WithCountersType$/WithCountersAmount$ and AttachedTo$ forms still refused on ChangeZone to the battlefield. Counters go on as the card enters, not afterwards.','changezone_counters_attached',ZM)
b('b4-changezone-stack-parent-command','B4: ChangeZone Origin.Stack, Defined Parent, Origin.Command/Exile','zone:ChangeZone.Origin,Parent,Command','ChangeZone with Origin$ Stack and Defined$ Parent (the resolving spell moves itself), and Origin$ Command and Origin$ Exile, including the hidden command-zone pick (Command Beacon).','changezone_stack_parent',ZM)
# ---- C
RS=[R+'replacement_spec.h',R+'replacement_spec.cpp']; RB=[E+'replacement_body.h',E+'replacement_body.cpp']; ES=G+'effect_support.cpp'
add('C','c0-penance-server','Penance: ChooseSource picker and once-only source shield',RS+[RE+'choose.cpp',E+'choose_handler.cpp',ES,G+'server_card.h'],'ChooseSource,chosenSource,nextOnly,preventShieldOf,usePreventShields,EndOfTurnBuff','IN SCOPE: the server half of Penance after PR 1347 (which parses the line): the ChooseSource picker in effects/choose_handler.cpp with its support check in effects/choose.cpp; an EndOfTurnBuff that stores the chosen source and a once-only flag; the damage source passed to preventShieldOf/usePreventShields so only the next damage from that source is prevented; then drop the `prevent:ValidSource` refusal for these lines. It is done only when the whole Penance shape works in a server test, including undo. An earlier partial test is in ' + _cfg.PLANS_DIR + '/backup-orchestrator-20261215/wip/penance. OUT OF SCOPE: targeted Card.IsRemembered and DamageTarget redirects.','','choosesource_prevention_test',['choosesource_prevention_spec_test'],deps=['sonnet-penance-choosesource-prevention'])
C1='design-replacewith-runchain.md'
design('C',C1,'C1',39,greps={'C1-1':'BoardEvalCache,ensureStaticIndex,faceOf','C1-2':'ReplacementSpec,ReplaceWith','C1-3':'planChain,RememberedCards','C1-4':'solveSingleDraw,orderReplacements','C1-5':'solveSingleDraw,WinsGame','C1-6':'planReplacementBody,Dig','C1-7':'planReplacementBody,Optional','C1-8':'planReplacementBody,GenericChoice','C1-9':'solveSingleDraw,ReplacedPlayer','C1-10':'solveSingleDraw,drawCards'})
L=open(C1,encoding='utf-8').read().splitlines()
reuse=next(i+1 for i,l in enumerate(L) if l.startswith('## How C2 and C3 reuse')); tail=[1,39,reuse,len(L)]
plan3=next(i+1 for i,l in enumerate(L) if l.startswith('## C1-3')); plan5=next(i+1 for i,l in enumerate(L) if l.startswith('## C1-5'))
def c(slug,title,files,grep,spec,test,lines=tail,doc=C1,deps=()): add('C',slug,title,files,grep,'IN SCOPE: '+spec,test+'_spec_test',test+'_test',['replacement_spec_test'],doc,lines,deps)
c('c2a-moved-runchain','C2a: Event$ Moved RunChain',RS+RB+[ES],'Moved,planReplacementBody,orderReplacements,usedReplacements','Event$ Moved replacement lines with a ReplaceWith$ <DB$> body (ChangeZone to exile, shuffle into library: Containment Priest, Hallowed Moonlight, Abandoned Sarcophagus, Frostwielder shapes), as the attached design says.','moved_runchain',[1,39,plan3,plan5-1,reuse,len(L)])
c('c2b-etb-tapped','C2b: ETBTapped, ETBUntapped and LandTapped',RS+[G+'server_enter_event.cpp',G+'server_enter_event.h'],'ETBTapped,ETBUntapped,LandTapped,EnterPlan','global and conditional ETBTapped, ETBUntapped and LandTapped replacements in server_enter_event.cpp (Archelos shape), skipped cheaply through the C1-1 mask.','etb_tapped_global')
c('c3a-damage-replace-effect','C3a: DamageDone DB$ ReplaceEffect',RS+[ES],'ReplaceEffect,DamageDone,orderReplacements','Event$ DamageDone lines whose body is DB$ ReplaceEffect, changing Affected or DamageAmount in place (SelflessDmg, DmgSelf, EnKorDmg, DmgTwice shapes).','damage_replace_effect')
c('c3b-damage-runchain','C3b: DamageDone RunChain',RS+RB+[ES,G+'server_combat.cpp'],'ReplaceCount,DamageAmount,DamageDone,planReplacementBody','Event$ DamageDone lines with a ReplaceWith$ <DB$> body that reads ReplaceCount$DamageAmount (put counters, mill, gain life: The Mindskinner, Bloatfly Swarm shapes). Plan every body before any damage step.','damage_runchain',[1,39,plan3,plan5-1,reuse,len(L)])
F3='design-object-memory.md'
FL=open(F3,encoding='utf-8').read().splitlines(); f12=next(i+1 for i,l in enumerate(FL) if l.startswith('## F3-12')); oos=next(i+1 for i,l in enumerate(FL) if l.startswith('## Out of scope'))
c('c4-untap-remembered','C4: replacement:Untap and replacement:remembered',RS+[RE+'effect_static.cpp',ES,G+'server_effect_statics.h',G+'server_effect_statics.cpp'],'replacement:Untap,replacement:remembered,EffectStatic','Event$ Untap replacement lines ("doesn\'t untap during its controller\'s untap step"), and replacement lines on an Effect that read remembered cards, using the accessor added by F3-12.','replacement_untap_remembered',[f12,oos-1],F3,['train-f3-12-memory-expose-to-replacements'])
# ---- D
CO=R+'statics/continuous.cpp'; AG=[R+'ability_grant.cpp',R+'ability_grant.h']; GA=[G+'server_granted_abilities.cpp',G+'server_granted_abilities.h']
def d(slug,title,files,grep,spec,test,deps=()): add('D',slug,title,files,grep,'IN SCOPE: '+spec,test+'_spec_test',test+'_test',deps=deps)
d('d1b-addtrigger-condition','D1b: Continuous AddTrigger and Condition (Mendicant Core)',[CO]+AG+GA+[R+'static_condition.cpp',R+'static_condition.h'],'AddTrigger,MaxSpeed,Condition','Continuous AddTrigger$ forms still refused and Continuous Condition$ (MaxSpeed and the other conditions the static_condition reader knows), so the full Mendicant Core script resolves on top of the player speed work in PR 1349. Include a whole-card test of that shape.','continuous_addtrigger_condition',['sonnet-player-speed-maxspeed'])
d('d2-addability-grants','D2: Continuous AddAbility and grants:staticAbilities',[CO]+AG+GA,'AddAbility,grants:staticAbilities,AddStaticAbility','the Continuous AddAbility$ <API> forms still refused and `grants:staticAbilities` (Druid Class, Monk Class, Restless Spire shapes).','continuous_addability')
d('d3-addkeyword-zones','D3: Continuous AddKeyword, AffectedZone Stack and Graveyard',[CO,R+'keyword_grant.cpp',R+'keyword_grant.h',G+'server_keyword_statics.cpp',G+'server_keyword_statics.h'],'AddKeyword,AffectedZone,zone-keyword','the Continuous AddKeyword$ forms still refused, AffectedZone$ Stack for granted Cascade, Replicate, Affinity and Lifelink, and AffectedZone$ Graveyard.','continuous_keyword_zones')
# ---- E
V=[R+'valid_selector.cpp',R+'valid_selector.h']
def e(slug,title,files,grep,spec,test,deps=()): add('E',slug,title,files,grep,'IN SCOPE: '+spec,test+'_spec_test',test+'_test',['valid_selector_test'],deps=deps)
e('e1-valid-player-you','E1: valid:Player, valid:You and the other ControlledBy forms',V+[R+'player_spec.cpp',R+'player_spec.h',SS],'valid:Player,ControlledBy,TargetedPlayerCtrl,PlayerSpec','the rest of E1 after PR 1346: `valid:Player`, raised by checkTargets in script_support.cpp for player ValidTgts$ (route these through PlayerSpec), `valid:You` as a base word, and ControlledBy TargetedController, Spawner, ParentTarget and ChosenPlayer.','valid_player_you',['sonnet-valid-player-you-controlledby'])
e('e2-valid-compare-negated','E2: stat comparisons and negated properties',V,'cmcLE,powerGE,valid:,Unknown','`valid:<stat><cmp><val>` with values that are not literals (X, SVars, Count$) and the `!<property>` negations still refused. An unknown property must stay unknown when negated.','valid_compare_negated')
e('e3-valid-shares-chosen-paired','E3: shares<Attr>, ChosenMode and Paired',V+[G+'server_rules_support.cpp'],'sharesNameWith,factsOf,CardFacts','the `shares<Attr>With` and `notShares<Attr>With` selectors still refused, plus ChosenMode* (Frostcliff Siege), Paired and PairedWith (Tandem Lookout), with the facts filled on the server.','valid_shares_paired')
# ---- F
T=[R+'trigger_spec.cpp',R+'trigger_spec.h',G+'server_trigger_offers.cpp']
def f(slug,title,files,grep,spec,rules,move,deps=()): add('F',slug,title,files,grep,'IN SCOPE: '+spec,rules,move,deps=deps)
f('f1-condition-remembered','F1: condition:Remembered and effect_static targets:none',[SS,RE+'effect_static.cpp',E+'effect_static_handler.cpp',E+'link_condition_gate.cpp',R+'link_condition.h'],'condition:Remembered,ConditionDefined,targets:none','`condition:Remembered` within one resolve (Saw in Half, Victimize, Cartographer\'s Hawk shapes), raised in script_support.cpp, and the `targets:none` site in effects/effect_static.cpp by keeping the parent\'s target for a following Effect link. CopyPermanent.TriggeredCards is already done. OUT OF SCOPE: memory that outlives one resolve (F3).','condition_remembered_spec_test','condition_remembered_test')
f('f2-validsa-trigger-filters','F2: SpellCast ValidSA and trigger Static, IsPresent, CheckSVar',T+[R+'trigger_spellcast.cpp',R+'trigger_spellcast.h'],'ValidSA,IsPresent,CheckSVar,Static','ValidSA$ on SpellCast and AbilityCast triggers, and the Static$, IsPresent$ and CheckSVar$ filters on every trigger mode that still refuses them (Thundermane Dragon, Boromir, Serra Paragon shapes). Put the filters in the shared trigger path, not once per mode.','trigger_filters_spec_test','trigger_filters_test')
design('F',F3,'F3',40,greps={'F3-1':'imprintedCards,chosenCards,RememberedObject','F3-2':'phaseOut,imprintedCards','F3-3':'CardRulesState,RememberedCards','F3-4':'RememberedCards,RememberTargets','F3-5':'RememberedCards,ConditionDefined','F3-6':'lastKnown,RememberedCards','F3-7':'RememberObjects','F3-8':'RememberObjects,DelayedTrigger','F3-9':'ImprintCards','F3-10':'trigger:remembered','F3-11':'ConditionDefined','F3-12':'RememberedObject,EffectStatic'})
f('f4-yarus-return','Yarus: ChangeZone ConditionDefined, whole dies-return chain',[E+'link_condition_gate.cpp',R+'link_condition.h',RE+'zone.cpp',E+'zone_handler.cpp'],'TurnFaceUp,ConditionDefined,FaceDown','ConditionDefined$ on ChangeZone, then the whole dies trigger of y/yarus_roar_of_the_old_gods.txt end to end with an invented card: return face down with RememberChanged$, the ConditionDefined$ TriggeredCard / ConditionPresent$ Card.Permanent gate, SetState TurnFaceUp on Remembered, Cleanup. An earlier partial test is in ' + _cfg.PLANS_DIR + '/backup-orchestrator-20261215/wip/yarus.','yarus_faceup_return_spec_test','yarus_faceup_return_test')
f('f5-magus-mana-rider','Magus Lucea Kane: AB$ Mana SubAbility copy rider',[R+'mana_ability.cpp',R+'mana_ability.h',R+'trigger_spellcast.cpp',R+'trigger_spellcast.h',G+'server_mana.cpp'],'SpellAbilityCast,HasXManaCost,OneOff,CopySpellAbility,riderRunnable','AB$ Mana | SubAbility$ DB$ Effect whose one-off SpellAbilityCast trigger (ValidSA$ Activated,Spell, HasXManaCost$ True) copies the next spell or ability with {X} and may choose new targets: add the mana, register the this-turn trigger, resolve the copy. Earlier partial work is on the local branch `wip/magus-mana-subability-1215` (read it with git show/diff; do not merge it blindly). OUT OF SCOPE: other SubAbility APIs on Mana.','mana_effect_rider_spec_test','mana_effect_rider_test')

import subprocess
BASE=set(subprocess.run(['git','-C','../cockatrice','ls-tree','-r','--name-only','commander/develop'],capture_output=True,text=True,check=True).stdout.split())
for i in items:
    i.pop('_t')
    new=[f for f in i['files'] if f not in BASE]
    if new:
        i['files']=[f for f in i['files'] if f in BASE]
        i['spec']+=' Also in scope, and yours to create if an earlier slice of this train has not already: '+', '.join(new)+'.'
    assert i['files'],i['slug']
q=json.load(open(BK,encoding='utf-8'))
cfg=q['config']; cfg['max_concurrent_workers']=10  # 6 real: the four protected cockatrice-w11-* markers count as 4
cfg['max_runtime_hours']=72.0; cfg['worker_timeout_sec']=5400; cfg['claude']['worker_max_turns']=110
parents=[('sonnet-penance-choosesource-prevention','Penance spec half'),('sonnet-changezone-hidden-changetype','B1 first part'),('sonnet-player-speed-maxspeed','D1a'),('sonnet-valid-player-you-controlledby','E1 first part')]
out=dict(config=cfg,parent_in_flight=[dict(slug=s,title=t,worktree='') for s,t in parents],items=items)
json.dump(out,open(OUT+'.tmp','w',encoding='utf-8',newline='\n'),indent=2,ensure_ascii=False); json.load(open(OUT+'.tmp',encoding='utf-8')); os.replace(OUT+'.tmp',OUT)
print(len(items),'items')
