<template>
  <div class="comic-studio">
    <!-- 页面级错误兜底：API/渲染全挂时给手机用户一个明确的错误而不是白屏 -->
    <el-alert
      v-if="pageError"
      type="error"
      :closable="true"
      show-icon
      class="page-error"
      :title="`页面初始化失败：${pageError}`"
      @close="pageError = ''"
    >
      <template #default>
        <pre class="page-error-stack">{{ pageErrorStack }}</pre>
        <el-button size="small" type="primary" @click="retryPageInit">重新加载</el-button>
      </template>
    </el-alert>

    <!-- 首次加载骨架：让用户立刻看到反馈，不再空白 -->
    <div v-if="loadingPage" class="page-loading">
      <el-skeleton :rows="6" animated />
    </div>

    <div class="page-head">
      <div>
        <h2>AI 漫剧工作台</h2>
        <p class="subtitle">像导演台一样分步制片：选集 → 看剧本 → 拆分镜 → 出图 → 合成，右侧随时查看内容与进度</p>
      </div>
      <el-button type="primary" @click="showCreateDialog = true">
        <el-icon><Plus /></el-icon> 新建漫剧项目
      </el-button>
    </div>

    <el-alert
      type="warning"
      :closable="false"
      show-icon
      class="provider-hint"
      v-if="productionForm.target !== 'landscape_drama'"
      title="发布档按红果正片来：近景对白说满约一分钟，字幕避开底部按钮，合成后给出封面和 hongguo.json。对白不够时不要靠静音垫时长。"
    />

    <el-card v-if="selected" shadow="never" class="reference-panel">
      <template #header>
        <div class="panel-title">
          <span>角色参考组</span>
          <span class="reference-panel-hint">主角参考不完整会阻塞高质量出图</span>
        </div>
      </template>
      <el-skeleton v-if="referenceLoading" :rows="3" animated />
      <el-alert
        v-else-if="referenceLoadError"
        type="error"
        :closable="false"
        :title="referenceLoadError"
      />
      <el-empty
        v-else-if="!referenceCharacters.length"
        description="项目还没有角色，请先在剧本工作台生成角色"
        :image-size="72"
      />
      <div v-else class="reference-group-grid">
        <section
          v-for="character in referenceCharacters"
          :key="character.id"
          class="reference-character-card"
        >
          <div class="reference-character-head">
            <div>
              <strong>{{ character.name }}</strong>
              <span class="reference-role">{{ character.reference_group.role_type }}</span>
            </div>
            <el-tag
              v-if="referenceGroupIsPrincipal(character.reference_group) && !character.reference_group.ready"
              type="danger"
              size="small"
            >
              阻塞 · 缺 {{ character.reference_group.missing.map(referenceMissingLabel).join('、') }}
            </el-tag>
            <el-tag
              v-else-if="referenceGroupIsPrincipal(character.reference_group)"
              type="success"
              size="small"
            >
              主角参考已齐
            </el-tag>
            <el-tag v-else type="info" size="small">
              次要角色 · {{ character.reference_group.ready ? '参考已齐' : '缺正面（不阻塞）' }}
            </el-tag>
          </div>

          <p v-if="character.image_preview_url" class="reference-portrait-note">
            现有角色立绘可作为正面回退：
            <a :href="character.image_preview_url" target="_blank">查看立绘</a>
          </p>

          <div class="reference-fields">
            <label class="reference-field">
              <span>正面</span>
              <el-input v-model="character.draft.front" :disabled="referenceBusy[character.id]" placeholder="/storage/... 或 https://..." clearable />
            </label>
            <label class="reference-field">
              <span>左侧面</span>
              <el-input v-model="character.draft.left_profile" :disabled="referenceBusy[character.id]" placeholder="/storage/... 或 https://..." clearable />
            </label>
            <label class="reference-field">
              <span>右侧面</span>
              <el-input v-model="character.draft.right_profile" :disabled="referenceBusy[character.id]" placeholder="/storage/... 或 https://..." clearable />
            </label>
            <label class="reference-field">
              <span>中性表情</span>
              <el-input v-model="character.draft.expressions.neutral" :disabled="referenceBusy[character.id]" placeholder="/storage/... 或 https://..." clearable />
            </label>
            <label class="reference-field">
              <span>补充表情</span>
              <el-input v-model="character.draft.expressions[character.draft.alternate_expression_key]" :disabled="referenceBusy[character.id]" placeholder="微笑、愤怒等参考图 URL" clearable />
            </label>
            <label class="reference-field">
              <span>主服装</span>
              <el-input v-model="character.draft.outfits.primary" :disabled="referenceBusy[character.id]" placeholder="/storage/... 或 https://..." clearable />
            </label>
            <label class="reference-field reference-field-wide">
              <span>身份锚点</span>
              <el-input v-model="character.draft.identity_prompt" :disabled="referenceBusy[character.id]" placeholder="稳定的脸型、发型、年龄等身份描述" clearable />
            </label>
          </div>

          <div v-if="referenceErrors[character.id]" class="reference-error">
            {{ referenceErrors[character.id] }}
          </div>
          <div class="reference-actions">
            <el-button
              type="primary"
              size="small"
              :loading="referenceBusy[character.id]"
              @click="saveReferenceGroup(character)"
            >
              保存参考组
            </el-button>
          </div>
        </section>
      </div>
    </el-card>

    <el-row :gutter="20" class="body">
      <!-- 左：制片单（对齐导演台） -->
      <el-col :xs="24" :md="24" :lg="9">
        <el-card shadow="never" class="panel">
          <template #header>
            <div class="panel-title"><span>今日漫剧制片单</span></div>
          </template>
          <el-form label-position="top" size="default">
            <el-form-item label="漫剧项目">
              <el-select
                v-model="selectedProjectId"
                filterable
                placeholder="选择或新建漫剧"
                style="width: 100%"
                @change="onProjectSelectChange"
              >
                <el-option
                  v-for="p in comicProjects"
                  :key="p.id"
                  :label="`${p.title} · ${p.total_episodes}集`"
                  :value="p.id"
                />
              </el-select>
              <el-button class="mt-8" link type="primary" @click="showCreateDialog = true">+ 新建漫剧</el-button>
            </el-form-item>
            <el-form-item v-if="selected" label="本集">
              <el-select
                v-model="selectedEpisodeId"
                filterable
                placeholder="选择分集"
                style="width: 100%"
                :loading="loadingEpisodes"
                @change="onEpisodeChange"
              >
                <el-option
                  v-for="ep in episodes"
                  :key="ep.id"
                  :label="`第 ${ep.episode_number} 集 · ${ep.title || '未命名'}${ep.has_script ? '' : '（无剧本）'}`"
                  :value="ep.id"
                />
              </el-select>
              <el-button v-if="selected" class="mt-8" link type="primary" @click="$router.push(`/workshop/${selected.id}`)">
                剧本工作台写稿 →
              </el-button>
            </el-form-item>
          </el-form>

          <div v-if="selected" class="asset-bar">
            <el-button size="small" :loading="portraitBusy" @click="ensurePortraits">角色立绘</el-button>
            <el-button size="small" :loading="bibleBusy" @click="syncBible">同步圣经</el-button>
            <el-button size="small" link type="primary" @click="openProductionDialog">制片预设</el-button>
            <span v-if="portraitHint" class="portrait-hint">{{ portraitHint }}</span>
          </div>

          <div v-if="selected" class="compose-opts compact">
            <span class="opts-label">合成选项</span>
            <el-radio-group v-model="composeOpts.profile" size="small">
              <el-radio-button value="publish">发布</el-radio-button>
              <el-radio-button value="preview">预览</el-radio-button>
            </el-radio-group>
            <el-checkbox v-model="autopilotAsync" size="small">后台跑</el-checkbox>
          </div>

          <div v-if="dashboard && selected" class="dashboard-mini">
            <span>已合成 {{ dashboard.composed_count }}/{{ dashboard.episode_count }}</span>
            <span>交付均分 {{ dashboard.average_delivery_score }}</span>
            <a class="proj-export-link" :href="comicProjectExportUrl(selected.id, 1, selected.total_episodes || 99)" target="_blank">批量 ZIP</a>
          </div>
        </el-card>
      </el-col>

      <!-- 右：工作台（剧本 + 分镜 + 成片） -->
      <el-col :xs="24" :md="24" :lg="15">
        <el-card shadow="never" class="panel status-panel">
          <template #header>
            <div class="panel-title">
              <span>本集工作台</span>
              <el-tag v-if="selectedEpisode" size="small" :type="epTagType(selectedEpisode)">
                {{ epStageLabel(selectedEpisode) }}
              </el-tag>
            </div>
          </template>

          <el-empty v-if="!selectedEpisode" description="左侧选择项目和分集，开始像导演台一样逐步制片" :image-size="100" />

          <template v-else>
            <el-alert v-if="productionLoadError" type="warning" :closable="false" :title="productionLoadError" class="production-load-error" />
            <ComicProductionConsole
              v-if="productionState"
              :state="productionState"
              :run="activeProductionRun"
              :selected-stage="selectedProductionStage"
              :clip-mode="productionForm.target === 'landscape_drama' ? 'ai' : clipMode"
              :landscape-drama="productionForm.target === 'landscape_drama'"
              :loading="productionLoading"
              @select-stage="selectedProductionStage = $event"
              @update:clip-mode="clipMode = $event"
              @run-stage="runProductionStage"
              @retry="retryProductionRun"
              @cancel="cancelProductionRun"
              @autopilot="runAutopilot(selectedEpisode)"
            />
            <ComicRepairQueue
              v-if="selectedEpisodeId"
              :episode-id="selectedEpisodeId"
              @changed="refreshProduction"
            />
            <div v-if="autopilotTask.message" class="task-progress">
              <el-progress
                :percentage="Math.max(0, Math.min(100, autopilotTask.progress))"
                :status="autopilotTask.status === 'failed' ? 'exception' : (autopilotTask.status === 'done' ? 'success' : (autopilotTask.status === 'review_required' ? 'warning' : undefined))"
                :stroke-width="14"
                :format="(p) => `${p}% · ${autopilotTask.message}`"
              />
              <details v-if="autopilotClipItems.length" class="clip-progress-detail">
                <summary>逐镜动作视频进度（{{ autopilotClipItems.length }} 镜）</summary>
                <p v-for="item in autopilotClipItems" :key="item.shot_number">
                  镜 {{ item.shot_number }} · {{ item.message || '等待处理' }}
                  <span v-if="item.submissions != null"> · 已提交请求 {{ item.submissions }} 次</span>
                  <span v-if="item.retry_at"> · 可续跑时间 {{ new Date(item.retry_at * 1000).toLocaleString() }}</span>
                  <span v-if="item.wait_deadline"> · 等待截止 {{ new Date(item.wait_deadline * 1000).toLocaleString() }}</span>
                </p>
              </details>
              <div v-if="autopilotTask.status === 'failed' && autopilotTask.error" class="task-error">
                <el-icon><CircleCloseFilled /></el-icon>
                <div class="task-error-body">
                  <div class="task-error-title">一键制片失败</div>
                  <div class="task-error-detail">{{ autopilotTask.error }}</div>
                  <div class="task-error-actions">
                    <el-button size="small" type="primary" :disabled="!!currentBusy" @click="runAutopilot(selectedEpisode, true)">
                      复用已保存进度继续制片
                    </el-button>
                    <el-button size="small" type="primary" plain @click="autopilotTask.error = ''">
                      知道了
                    </el-button>
                  </div>
                </div>
              </div>
            </div>

            <ComicTaskHistory v-if="selectedEpisodeId" :key="selectedEpisodeId" :episode-id="selectedEpisodeId"
              :task-status="[autopilotTask.status, activeProductionRun?.status].join(':')" />
            <div v-if="episodeQuality" class="quality-panel wide">
              <el-progress
                :percentage="episodeQuality.continuity?.score ?? 0"
                :status="episodeQuality.ready_to_compose ? 'success' : 'warning'"
              />
              <p v-if="episodeQuality.delivery_score" class="meta-line">
                交付 {{ episodeQuality.delivery_score.grade }}（{{ episodeQuality.delivery_score.score }}）
                · 连续性 {{ episodeQuality.continuity?.score ?? 0 }}/100
              </p>
              <div v-if="episodeStoryFindings.length" class="story-findings">
                <div
                  v-for="finding in episodeStoryFindings"
                  :key="`${finding.code}:${finding.severity}:${finding.message}`"
                  class="story-finding"
                >
                  <el-tag
                    size="small"
                    :type="finding.severity === 'blocking' ? 'danger' : (finding.severity === 'warning' ? 'warning' : 'info')"
                  >
                    {{ finding.severity === 'blocking' ? '阻塞' : (finding.severity === 'warning' ? '警告' : '提示') }}
                  </el-tag>
                  <span>{{ finding.message }}</span>
                </div>
              </div>
            </div>

            <div v-if="gateBlock" class="gate-block">
              <div class="gate-block-head">
                <el-tag type="danger" size="small">质量门禁拦截</el-tag>
                <span class="gate-block-title">本集未开拍 · 0 张图 · 0 费用</span>
                <span class="gate-block-score">
                  {{ gateBlock.score }} / {{ gateBlock.threshold }} 分
                </span>
                <el-button link size="small" @click="gateBlock = null">关闭</el-button>
              </div>
              <ul class="gate-block-list">
                <li v-for="item in gateBlock.items" :key="item.code">
                  <strong>{{ item.message }}</strong>
                  <span class="gate-block-repair">→ {{ item.repair }}</span>
                </li>
              </ul>
            </div>

            <el-tabs v-model="workbenchTab" class="workbench-tabs">
              <el-tab-pane label="剧本" name="script">
                <div v-loading="loadingScript" class="script-pane">
                  <el-empty v-if="!episodeScript?.script_content" description="还没有剧本，去剧本工作台生成或粘贴" />
                  <pre v-else class="script-body">{{ episodeScript.script_content }}</pre>
                </div>
              </el-tab-pane>
              <el-tab-pane :label="`分镜 (${storyboardData?.shots?.length ?? 0})`" name="storyboards">
                <div v-loading="loadingStoryboards" class="storyboard-pane">
                  <el-empty v-if="!storyboardData?.shots?.length" description="尚未拆分镜，点击左侧「执行本步」或「拆分镜」" />
                  <div v-else class="shot-grid">
                    <div v-for="(shot, index) in storyboardData.shots" :key="shot.storyboard_id" class="shot-card">
                      <div class="shot-thumb">
                        <video v-if="shot.video_url" :src="shot.video_url" controls preload="metadata" style="width:100%" />
                        <img v-else-if="shot.first_frame_image" :src="shot.first_frame_image" alt="" />
                        <div v-else class="shot-placeholder">镜 {{ shot.shot_number }}</div>
                      </div>
                      <div class="shot-meta">
                        <div class="shot-head">
                          <strong>#{{ shot.shot_number }}</strong>
                          <el-tag size="small">{{ shot.status }}</el-tag>
                          <span class="shot-time">{{ shot.timeline_start }}–{{ shot.timeline_end }}s</span>
                        </div>
                        <el-button v-if="productionForm.target === 'landscape_drama'" size="small" link @click="editDirection(shot)">修改镜头调度</el-button>
                        <el-button v-if="productionForm.target === 'landscape_drama' && (shot.video_url || shot.first_frame_image)"
                                   size="small" link @click="reframeShot = shot">
                          {{ shot.motion?.reframe ? `取景 ${shot.motion.reframe.zoom}×` : '局部取景' }}
                        </el-button>
                        <el-button v-if="productionForm.target === 'landscape_drama' && shot.motion?.dialogue_cut_at == null" size="small" link @click="editShotSeconds(shot)">
                          {{ shot.motion?.edit_seconds != null ? `剪辑 ${shot.motion.edit_seconds} 秒` : '设置剪辑长度' }}
                        </el-button>
                        <el-button v-if="productionForm.target === 'landscape_drama' && shot.first_frame_image" size="small" link @click="editPerformance(shot)">调整表演动作</el-button>
                        <p v-if="shot.description" class="shot-desc">{{ shot.description }}</p>
                        <p v-else-if="shot.image_prompt" class="shot-desc muted">{{ shot.image_prompt }}</p>
                        <details v-if="shot.motion?.props?.length" class="clip-progress-detail">
                          <summary>道具与持有状态</summary>
                          <div v-for="prop in shot.motion.props" :key="prop.name">
                            <b>{{ prop.name }}</b> · {{ [prop.shape, prop.material, prop.scale].filter(Boolean).join('，') }}
                            <p>起幅 · {{ propStateLabel(prop.start, prop.visible_start) }}</p>
                            <p v-if="prop.action">{{ prop.action }}</p>
                            <p>收幅 · {{ propStateLabel(prop.end, prop.visible_end) }}</p>
                            <p v-for="note in prop.continuity_notes || []" :key="note">复核 · {{ note }}</p>
                          </div>
                        </details>
                        <el-button v-if="shot.dialogue && productionForm.target === 'landscape_drama'" link size="small" @click="previewVoice(shot)">试听对白</el-button>
                        <el-button v-if="shot.dialogue && shot.video_url && productionForm.target === 'landscape_drama'" link size="small" @click="selectNativeVoice(shot)">
                          {{ shot.motion?.native_dialogue ? '调整原声选区' : '试听并采用镜头原声' }}
                        </el-button>
                        <el-button v-if="shot.motion?.native_dialogue" link size="small" @click="selectNativeVoice(shot, true)">改用角色配音</el-button>
                        <el-button v-if="shot.dialogue && !shot.motion?.native_dialogue && productionForm.target === 'landscape_drama'" link size="small" @click="editVoiceStart(shot)">调整开口时间</el-button>
                        <el-button v-if="shot.dialogue && !shot.motion?.native_dialogue && productionForm.target === 'landscape_drama'" link size="small" @click="editVoiceRate(shot)">语速 {{ shot.motion?.voice_rate ?? 1 }}×</el-button>
                        <el-button
                          v-if="productionForm.target === 'landscape_drama' && (shot.motion?.dialogue_cut_at != null || (shot.dialogue && index + 1 < storyboardData.shots.length))"
                          link size="small" @click="editDialogueCut(shot)"
                        >
                          {{ shot.motion?.dialogue_cut_at != null ? `跨镜切点 ${shot.motion.dialogue_cut_at} 秒` : '设置跨镜对白' }}
                        </el-button>
                        <audio v-if="shot.audio_url" :src="shot.audio_url" controls />
                        <p v-if="shot.dialogue" class="shot-dialogue">「{{ shot.dialogue }}」</p>
                      </div>
                    </div>
                  </div>
                </div>
              </el-tab-pane>
              <el-tab-pane label="成片" name="video">
                <div class="video-pane">
                  <video v-if="currentVideoUrl" :src="currentVideoUrl" controls preload="metadata" class="episode-player" />
                  <el-empty v-else-if="!reviewCandidates.length" description="合成完成后在这里预览 MP4" />
                  <a v-if="currentVideoUrl" :href="currentVideoUrl" :download="(selectedEpisode?.title || '成片') + '.mp4'" class="dl">下载成片</a>

                  <p v-if="candidateLoadError" class="task-error-detail">{{ candidateLoadError }}</p>
                  <article v-for="(candidate, index) in reviewCandidates" :key="candidate.run_id" class="review-candidate">
                    <details :open="index === 0 && !currentVideoUrl">
                      <summary>待返工候选片 · {{ candidate.finished_at ? new Date(candidate.finished_at).toLocaleString() : candidate.run_id }}</summary>
                      <p>{{ candidate.message }}<span v-if="candidate.failed_shot_numbers.length">，涉及镜头 {{ candidate.failed_shot_numbers.join('、') }}</span></p>
                      <ul v-if="candidate.issues.length">
                        <li v-for="issue in candidate.issues" :key="issue.code">{{ issue.detail }}</li>
                      </ul>
                      <video :src="candidate.video_url" controls preload="none" class="episode-player" />
                      <a :href="candidate.video_url" :download="`待返工-${candidate.run_id}.mp4`" class="dl">下载此候选版</a>
                    </details>
                  </article>
                  <!-- 本项目所有集的历史成片 -->
                  <div v-if="projectComposedVideos.length > 1" class="all-eps-section">
                    <div class="section-title">
                      <el-icon><Film /></el-icon>
                      <span>本项目所有集历史成片（按集数排序）</span>
                    </div>
                    <div class="all-eps-grid">
                      <div
                        v-for="ev in projectComposedVideos"
                        :key="ev.episode_id"
                        class="all-ep-card"
                        :class="{ active: ev.episode_id === selectedEpisode?.id }"
                        @click="selectHistoryEpisode(ev)"
                      >
                        <video
                          :src="ev.video_url"
                          preload="none"
                          playsinline
                          muted
                          class="all-ep-video"
                          @mouseenter="ev._hover = true"
                          @mouseleave="ev._hover = false"
                        />
                        <div class="all-ep-info">
                          <div class="all-ep-num">EP{{ ev.episode_number }} · {{ ev.title || '第' + ev.episode_number + '集' }}</div>
                          <div class="all-ep-meta">
                            <span class="all-ep-shot-count">{{ ev.shot_count || 0 }} 镜</span>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </el-tab-pane>
            </el-tabs>

            <div v-if="pipelineLogs.length" class="log-box">
              <div class="log-title">制片日志</div>
              <div v-for="(line, i) in pipelineLogs.slice().reverse().slice(0, 8)" :key="i" class="log-line">
                <span class="log-time">{{ line.time }}</span> {{ line.message }}
              </div>
            </div>
          </template>
        </el-card>
      </el-col>
    </el-row>

    <!-- 新建漫剧项目 -->
    <ComicReframeDialog v-if="reframeShot && selectedEpisodeId" :shot="reframeShot" :episode-id="selectedEpisodeId"
                        @saved="refreshWorkbench" @close="reframeShot = null" />
    <el-dialog v-model="showCreateDialog" title="新建漫剧项目" width="480px">
      <el-form :model="form" label-width="64px">
        <el-form-item label="剧名" required>
          <el-input v-model="form.title" placeholder="给你的漫剧起个名字" />
        </el-form-item>
        <el-form-item label="题材">
          <template v-if="recipeOptions.length">
            <el-select v-model="form.recipe_name" placeholder="选择类型自动套用默认参数" style="width: 100%">
              <el-option
                v-for="r in recipeOptions"
                :key="r.name"
                :label="r.label"
                :value="r.name"
              >
                <span style="float: left">{{ r.label }}</span>
                <span style="float: right; color: #999; font-size: 12px; margin-left: 12px">{{ r.description }}</span>
              </el-option>
            </el-select>
            <div v-if="selectedRecipe" class="recipe-hint">
              <el-tag size="small" type="info">画风：{{ selectedRecipe.style }}</el-tag>
              <el-tag size="small" type="info">光影：{{ selectedRecipe.lighting }}</el-tag>
              <el-tag size="small" type="info">{{ selectedRecipe.min_shots }}-{{ selectedRecipe.max_shots }} 镜</el-tag>
            </div>
          </template>
          <el-select v-else v-model="form.genre" style="width: 100%">
            <el-option label="都市情感" value="都市情感" />
            <el-option label="霸道总裁" value="霸道总裁" />
            <el-option label="甜宠" value="甜宠" />
            <el-option label="重生穿越" value="重生穿越" />
            <el-option label="古装宫廷" value="古装宫廷" />
            <el-option label="悬疑探案" value="悬疑探案" />
          </el-select>
        </el-form-item>
        <el-form-item label="首集故事"><el-input v-model="form.opening_story" type="textarea" :rows="5" placeholder="输入原创故事，可包含场景、动作与对白" /></el-form-item>
        <el-form-item label="制片目标"><el-checkbox v-model="form.landscape_drama">横屏剧情漫剧</el-checkbox></el-form-item>
        <el-form-item v-if="form.landscape_drama" label="单集秒数">
          <el-input-number v-model="form.target_seconds" :min="15" :max="600" :step="5" />
        </el-form-item>
        <el-form-item v-if="form.landscape_drama" label="模型选择">
          <el-checkbox v-model="form.reuse_landscape_models">沿用最近横屏成片项目的模型</el-checkbox>
        </el-form-item>
        <el-form-item label="集数">
          <el-slider v-model="form.total_episodes" :min="1" :max="60" :step="1" show-input />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showCreateDialog = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="createComicProject">创建</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="showProductionDialog" title="漫剧制片预设" width="520px" @open="loadProduction">
      <el-form label-width="120px" size="small">
        <el-form-item label="制片目标"><el-select v-model="productionForm.target"><el-option label="漫画漫剧" value="comic" /><el-option label="横屏剧情漫剧" value="landscape_drama" /></el-select></el-form-item>
        <el-form-item label="分镜模型">
          <el-select v-model="productionForm.text_config_id" clearable placeholder="使用平台默认">
            <el-option v-for="model in textModels" :key="model.id" :label="model.model" :value="model.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="动作视频模型" v-if="productionForm.target === 'landscape_drama'">
          <el-select v-model="productionForm.video_config_id" clearable placeholder="使用平台默认">
            <el-option v-for="model in videoModels" :key="model.id" :label="model.name + ' · ' + model.model" :value="model.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="默认档位">
          <el-radio-group v-model="productionForm.default_profile">
            <el-radio-button value="publish">发布</el-radio-button>
            <el-radio-button value="preview">预览</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="productionForm.target === 'landscape_drama'" label="供应商拥塞">
          <el-select v-model="productionForm.admission_wait_minutes">
            <el-option label="快速返回 · 无进展时最多重试两轮" :value="0" />
            <el-option label="首次拥塞后自动等候最多 30 分钟" :value="30" />
            <el-option label="首次拥塞后自动等候最多 120 分钟" :value="120" />
          </el-select>
        </el-form-item>
        <el-form-item label="镜间转场"><el-switch v-model="productionForm.use_transitions" /></el-form-item>
        <el-form-item label="多角色配音"><el-switch v-model="productionForm.multi_voice" /></el-form-item>
        <el-form-item label="加强运镜"><el-switch v-model="productionForm.use_parallax" /></el-form-item>
        <el-form-item label="题材 BGM"><el-switch v-model="productionForm.include_bgm" /></el-form-item>
        <el-form-item label="烧字幕"><el-switch v-model="productionForm.burn_subtitles" /></el-form-item>
        <el-form-item label="跳过已有图"><el-switch v-model="productionForm.skip_existing_images" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showProductionDialog = false">取消</el-button>
        <el-button type="primary" :loading="productionSaving" @click="saveProduction">保存到项目</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { h, ref, computed, onMounted, onUnmounted, onErrorCaptured, reactive, watch } from 'vue'
import api from '../api'
import {
  composeComicEpisode,
  comicEpisodeExportUrl,
  comicEpisodeVideoUrl,
  comicProjectExportUrl,
  generateComicImages,
  generatePortraits,
  getComicDashboard,
  getComicProduction,
  getComicQuality,
  getComicStoryboards,
  getComicTask,
  getPortraitStatus,
  prepComicEpisode,
  repairComicPrep,
  saveComicProduction,
  syncBibleFromCharacters,
  runComicAutopilot,
  checkEpisodeRelease,
  getProjectCharacters,
  updateCharacterReferenceGroup,
} from '../api/comic'
import type {
  CharacterReferenceGroup,
  CharacterReferenceGroupUpdate,
  ComicCharacterReference,
} from '../api/comic'
import { ElMessage, ElMessageBox } from 'element-plus'
import ComicProductionConsole from '../components/comic/ComicProductionConsole.vue'
import ComicRepairQueue from '../components/comic/ComicRepairQueue.vue'
import ComicReframeDialog from '../components/comic/ComicReframeDialog.vue'
import ComicTaskHistory from '../components/comic/ComicTaskHistory.vue'
import { useComicProduction } from '../composables/useComicProduction'
import { listComicRecipes, getComicRecipe, type RecipeOption, type ComicRecipe } from '../api/comicRecipes'
import {
  createComicReferenceCoordinator,
  formatReferenceApiError,
  referenceEditorFromCharacter,
  referenceUpdateFromDraft,
} from '../utils/comicReferenceGroup.mjs'
import { classifyComicAutopilotResult } from '../utils/comicAutopilotResult.mjs'

const loadingProjects = ref(false)
const loadingEpisodes = ref(false)
const creating = ref(false)
const showCreateDialog = ref(false)

const route = useRoute()
const router = useRouter()
const projects = ref<any[]>([])
const selected = ref<any | null>(null)
const selectedProjectId = ref<number | null>(null)
const selectedEpisodeId = ref<number | null>(null)
const {
  productionState,
  activeRun: activeProductionRun,
  selectedStage: selectedProductionStage,
  clipMode,
  loading: productionLoading,
  loadError: productionLoadError,
  refresh: refreshProduction,
  runStage: runProductionStage,
  retryRun: retryProductionRun,
  cancelRun: cancelProductionRun,
} = useComicProduction(selectedEpisodeId)
const episodes = ref<any[]>([])
const pipelineDepth = ref<'prep' | 'images' | 'compose' | 'full'>('full')
const workbenchTab = ref('script')

// 质量门禁拦截提示：后端在生图/合成前直接返回 0 张，这里把原因讲清楚
const GATE_REPAIR: Record<string, string> = {
  storyboard_editorial_report_missing: '先在剧本页跑一次正式编辑评审，生成当前剧本对应的审核报告',
  storyboard_quality_failed: '分镜总分低于阈值，按下面条目改完再重试',
  storyboard_pace_gap: '连续超过 25 秒没有剧情或情绪推进，补动作、反应或反转',
  storyboard_opening_density_low: '开场前 15 秒要有多个可观察事件，别用旁白铺垫',
  storyboard_shot_too_long: '单镜时长过长，拆成两个有动作变化的镜头',
  storyboard_duplicate_shot: '有重复镜头，换景别或换动作',
  opening_hook_missing: '前 15 秒加入可见冲突、威胁、反常行动或未解问题',
  payoff_missing: '中段要有一个反转、兑现或决定后果',
  cliffhanger_missing: '结尾留下新问题、危险、揭示或被打断的动作',
}
const gateBlock = ref<null | {
  score: number
  threshold: number
  items: { code: string; message: string; repair: string }[]
}>(null)

function applyGateBlock(res: any): boolean {
  const codes: string[] = Array.isArray(res?.repair_codes) ? res.repair_codes : []
  const blocked = Array.isArray(res?.warnings)
    ? res.warnings.some((w: string) => String(w).startsWith('storyboard_quality_blocked'))
    : codes.length > 0
  if (!blocked && !codes.length) {
    gateBlock.value = null
    return false
  }
  const quality = res?.storyboard_quality || {}
  const source = Array.isArray(quality.blockers) ? quality.blockers : []
  const items = (source.length ? source : codes.map((code: string) => ({ code, message: code })))
    .filter((item: any) => item.severity !== 'warning')
    .map((item: any) => ({
      code: String(item.code || ''),
      message: String(item.message || item.code || '未通过质量门禁'),
      repair: GATE_REPAIR[String(item.code || '')] || '按提示修改后重试',
    }))
  gateBlock.value = {
    score: Number(quality.score ?? 0),
    threshold: Number(quality.threshold ?? 80),
    items: items.length
      ? items
      : [{ code: 'blocked', message: '未通过质量门禁', repair: '按提示修改后重试' }],
  }
  return true
}

watch(selectedEpisodeId, () => {
  gateBlock.value = null
})

// 走分步生产（stage run）这条路时，门禁结果在 run.output_summary 里，不会走上面的响应体
let lastGatedRunId = ''
watch(activeProductionRun, (run) => {
  if (!run || ['queued', 'running'].includes(run.status)) return
  if (run.id === lastGatedRunId) return
  const summary = run.output_summary
  if (!summary?.quality_blocked) return
  lastGatedRunId = run.id
  if (applyGateBlock(summary)) {
    ElMessage.error(`质量门禁拦截：${run.stage} 步骤未执行、0 费用，原因见下方`)
    pushLog(`质量门禁拦截：${run.stage} 步骤未调用媒体服务`)
  }
})

function isCurrentEpisodeQuery(projectId: number | null, episodeId: number | null) {
  return Boolean(projectId && episodeId &&
    route.query.project === String(projectId) && route.query.episode === String(episodeId))
}

watch(workbenchTab, (tab) => {
  if (!isCurrentEpisodeQuery(selectedProjectId.value, selectedEpisodeId.value)) return
  const videoTab = tab === 'video' ? 'video' : undefined
  if (route.query.tab === videoTab) return
  void router.replace({ query: { ...route.query, tab: videoTab } })
})
const episodeScript = ref<any>(null)
const storyboardData = ref<any>(null)
const loadingScript = ref(false)
const loadingStoryboards = ref(false)
const pipelineLogs = ref<{ time: string; message: string }[]>([])
const busy = reactive<Record<number, string>>({})
const videos = reactive<Record<number, string>>({})
const quality = reactive<Record<number, any>>({})
const portraitBusy = ref(false)
const portraitHint = ref('')
const bibleBusy = ref(false)
const bibleHint = ref('')
const composeOpts = reactive({
  profile: 'publish' as 'publish' | 'preview',
  use_transitions: true,
  multi_voice: true,
  use_parallax: false,
  include_bgm: true,
  burn_subtitles: true,
})
const dashboard = ref<any>(null)
const autopilotAsync = ref(true)
type AutopilotDepth = 'prep' | 'images' | 'compose' | 'full'
const autopilotTask = reactive({ progress: 0, status: '', message: '', error: '', depth: 'full' as AutopilotDepth })
function propStateLabel(state: any, visible: boolean) {
  const parts = [visible === false ? '镜外' : '', state?.holder, state?.hand, state?.landmark, state?.side,
    state?.place, state?.facing ? `面向${state.facing}` : '', state?.condition,
    state?.count == null ? '' : `数量 ${state.count}`].filter(Boolean)
  return parts.join('，') || '未指定'
}
const autopilotClipItems = ref<{shot_number: number, message?: string, submissions?: number, retry_at?: number, wait_deadline?: number}[]>([])
let autopilotPollTimer: ReturnType<typeof setInterval> | null = null
const showProductionDialog = ref(false)
const reframeShot = ref<any>(null)
const productionSaving = ref(false)
const videoModels = ref<{id:number, name:string, model:string}[]>([])
const textModels = ref<{id:number, model:string}[]>([])
const productionForm = reactive({
  text_config_id: null as number | null,
  video_config_id: null as number | null,
  admission_wait_minutes: 0,
  target: 'comic',
  default_profile: 'publish',
  use_transitions: true,
  multi_voice: true,
  use_parallax: false,
  include_bgm: true,
  burn_subtitles: true,
  skip_existing_images: true,
})

type ReferenceDraft = {
  front: string
  left_profile: string
  right_profile: string
  expressions: Record<string, string>
  outfits: Record<string, string>
  alternate_expression_key: string
  identity_prompt: string
}

type ReferenceCharacterEditor = ComicCharacterReference & { draft: ReferenceDraft }

const referenceCharacters = ref<ReferenceCharacterEditor[]>([])
const referenceLoading = ref(false)
const referenceLoadError = ref('')
const referenceBusy = reactive<Record<number, boolean>>({})
const referenceErrors = reactive<Record<number, string>>({})
const referenceCoordinator = createComicReferenceCoordinator()

function referenceGroupIsPrincipal(group: CharacterReferenceGroup) {
  return ['protagonist', 'antagonist', 'supporting'].includes(group.role_type)
}

const referenceMissingLabels: Record<string, string> = {
  front: '正面',
  left_profile: '左侧面',
  right_profile: '右侧面',
  'expressions.neutral': '中性表情',
  'expressions.count': '第二种表情',
  'outfits.primary': '主服装',
}

function referenceMissingLabel(value: string) {
  return referenceMissingLabels[value] || value
}

async function loadReferenceGroups(
  projectId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  const loadRequest = referenceCoordinator.startLoad(projectRequest)
  if (!referenceCoordinator.isCurrentLoad(loadRequest)) return
  referenceLoading.value = true
  referenceLoadError.value = ''
  try {
    const characters = await getProjectCharacters(projectId)
    if (referenceCoordinator.isCurrentLoad(loadRequest)) {
      referenceCharacters.value = characters.map(referenceEditorFromCharacter) as ReferenceCharacterEditor[]
    }
  } catch (error: any) {
    if (referenceCoordinator.isCurrentLoad(loadRequest)) {
      referenceCharacters.value = []
      referenceLoadError.value = formatReferenceApiError(error)
    }
  } finally {
    if (referenceCoordinator.finishLoad(loadRequest)) referenceLoading.value = false
  }
}

async function saveReferenceGroup(character: ReferenceCharacterEditor) {
  const projectRequest = referenceCoordinator.currentProjectToken()
  if (
    !projectRequest
    || !referenceCoordinator.isCurrentProject(projectRequest)
    || !referenceCharacters.value.includes(character)
  ) return
  const saveRequest = referenceCoordinator.startSave(projectRequest.projectId, character.id)
  referenceBusy[character.id] = true
  referenceErrors[character.id] = ''
  const body = referenceUpdateFromDraft(character.draft) as CharacterReferenceGroupUpdate
  try {
    const canonical = await updateCharacterReferenceGroup(character.id, body)
    if (
      referenceCoordinator.isCurrentSave(saveRequest)
      && referenceCharacters.value.includes(character)
    ) {
      const index = referenceCharacters.value.indexOf(character)
      referenceCharacters.value[index] = referenceEditorFromCharacter({
        ...character,
        reference_group: canonical,
      }) as ReferenceCharacterEditor
      ElMessage.success(`${character.name} 的参考组已保存`)
    }
  } catch (error: any) {
    if (
      referenceCoordinator.isCurrentSave(saveRequest)
      && referenceCharacters.value.includes(character)
    ) {
      referenceErrors[character.id] = formatReferenceApiError(error)
    }
  } finally {
    if (referenceCoordinator.finishSave(saveRequest)) {
      referenceBusy[character.id] = false
    }
  }
}

type ConfirmableComicAction =
  | 'prep'
  | 'images'
  | 'compose'
  | 'repair'
  | 'autopilot'
  | 'portraits'
  | 'bible'

const confirmCopy: Record<ConfirmableComicAction, { title: string; message: string }> = {
  prep: {
    title: '确认拆分镜',
    message: '将根据当前剧本重新拆分镜，可能覆盖已有分镜内容。',
  },
  repair: {
    title: '确认修复分镜',
    message: '将自动修复当前分镜 prompt/结构，可能覆盖已有分镜字段。',
  },
  images: {
    title: '确认出图',
    message: '将调用图片 provider 生成分镜图，可能消耗额度。',
  },
  compose: {
    title: '确认合成',
    message: '将调用 TTS provider 并重新合成当前集 MP4，可能覆盖已有成片。',
  },
  autopilot: {
    title: '确认一键制片',
    message: '将按当前生产深度继续执行拆分镜、出图和合成，可能消耗 AI provider 额度。',
  },
  portraits: {
    title: '确认生成角色立绘',
    message: '将调用图片 provider 生成角色立绘，可能消耗额度。',
  },
  bible: {
    title: '确认同步圣经',
    message: '将用当前角色信息同步项目角色圣经，可能覆盖已有圣经设定。',
  },
}

const form = ref({
  opening_story: '',
  landscape_drama: false,
  reuse_landscape_models: true,
  target_seconds: 35,
  title: '',
  genre: '都市情感',
  recipe_name: '',
  total_episodes: 6,
  production_mode: 'comic',
})

const recipeOptions = ref<RecipeOption[]>([])
const selectedRecipe = ref<ComicRecipe | null>(null)

async function loadRecipes() {
  try {
    recipeOptions.value = await listComicRecipes()
  } catch (e) {
    console.error('加载 recipe 失败', e)
    ElMessage.warning('类型模板加载失败，使用默认列表')
  }
}

watch(() => form.value.recipe_name, async (newName) => {
  if (!newName) { selectedRecipe.value = null; return }
  try {
    selectedRecipe.value = await getComicRecipe(newName)
  } catch {
    selectedRecipe.value = null
  }
})

const comicProjects = computed(() =>
  projects.value.filter((p) => p.production_mode === 'comic')
)

const selectedEpisode = computed(() =>
  episodes.value.find((e) => e.id === selectedEpisodeId.value) || null,
)

const episodeQuality = computed(() =>
  selectedEpisodeId.value ? quality[selectedEpisodeId.value] : null,
)

function displayStoryFindings(value: unknown) {
  if (!Array.isArray(value)) return []
  return value.filter((finding: any) => (
    finding
    && typeof finding === 'object'
    && typeof finding.code === 'string'
    && typeof finding.severity === 'string'
    && typeof finding.message === 'string'
    && finding.message.trim()
  ))
}

const episodeStoryFindings = computed(() =>
  displayStoryFindings(episodeQuality.value?.story_quality?.findings),
)

const currentBusy = computed(() =>
  selectedEpisodeId.value ? busy[selectedEpisodeId.value] : '',
)

const currentVideoUrl = computed(() =>
  selectedEpisodeId.value ? videos[selectedEpisodeId.value] : '',
)

// 本项目所有已合成集的历史成片（用于跨集浏览）
const reviewCandidates = ref<any[]>([])
const candidateLoadError = ref('')
watch(
  () => [selectedEpisodeId.value, workbenchTab.value, autopilotTask.status, activeProductionRun.value?.status],
  async (_, __, onCleanup) => {
    let active = true
    onCleanup(() => { active = false })
    reviewCandidates.value = []
    candidateLoadError.value = ''
    if (workbenchTab.value !== 'video' || !selectedEpisodeId.value) return
    try {
      const result: any = await api.get(`/comic/episodes/${selectedEpisodeId.value}/review-candidates`)
      if (active) reviewCandidates.value = result.candidates || []
    } catch {
      if (active) candidateLoadError.value = '待返工候选片记录加载失败'
    }
  },
)

const projectComposedVideos = ref<any[]>([])
let projectVideosLoaded = 0  // 记录项目 id，避免重复请求

async function loadProjectComposedVideos(
  projectId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!projectId) {
    projectComposedVideos.value = []
    return
  }
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  if (projectVideosLoaded === projectId) return  // 已经加载过这个项目
  try {
    const res: any = await api.get(`/comic/projects/${projectId}/composed-videos`)
    if (referenceCoordinator.isCurrentProject(projectRequest)) {
      projectComposedVideos.value = (res.videos || []).map((v: any) => ({ ...v, _hover: false }))
      projectVideosLoaded = projectId
    }
  } catch (e) {
    if (referenceCoordinator.isCurrentProject(projectRequest)) {
      projectComposedVideos.value = []
    }
  }
}

// 监听 selected.value 变化（切换项目），重新加载历史成片
watch(() => selected.value?.id, (newId) => {
  const projectRequest = referenceCoordinator.currentProjectToken()
  if (newId && referenceCoordinator.isCurrentProject(projectRequest)) {
    loadProjectComposedVideos(newId, projectRequest)
  } else if (!newId) {
    projectComposedVideos.value = []
  }
})

async function selectHistoryEpisode(ev: any) {
  selectedEpisodeId.value = ev.episode_id
  await onEpisodeChange(ev.episode_id)
  workbenchTab.value = 'video'
}

const episodeStepActive = computed(() => {
  const ep = selectedEpisode.value
  const q = episodeQuality.value
  if (currentVideoUrl.value) return 4
  const imgReady = q?.stats?.image_ready_count ?? 0
  const sbCount = q?.stats?.storyboard_count ?? storyboardData.value?.shots?.length ?? 0
  if (imgReady > 0 || ep?.status === 'image_ready') return 3
  if (sbCount > 0) return 2
  if (episodeScript.value?.script_content || ep?.has_script) return 1
  return 0
})

const currentStepButtonLabel = computed(() => {
  const labels: Record<string, string> = {
    prep: '执行：拆分镜',
    images: '执行：出图',
    compose: '执行：合成',
    full: '执行：一键成片',
  }
  return labels[pipelineDepth.value] || '执行本步'
})

const canRunCurrentStep = computed(() => {
  if (!selectedEpisode.value) return false
  if (pipelineDepth.value === 'prep' || pipelineDepth.value === 'full') {
    return !!(episodeScript.value?.script_content || selectedEpisode.value.has_script)
  }
  if (pipelineDepth.value === 'images') {
    return (storyboardData.value?.shots?.length ?? 0) > 0
  }
  if (pipelineDepth.value === 'compose') {
    if (!episodeQuality.value) return (storyboardData.value?.shots?.length ?? 0) > 0
    return !!episodeQuality.value.ready_to_compose
  }
  return true
})

const epStageLabel = (ep: any) => {
  const map: Record<string, string> = {
    prepped: '已拆分镜',
    review_required: '待人工复核',
    image_ready: '已出图',
    composed: '已合成',
    done: '已完成',
  }
  return map[ep.status] || '待处理'
}
const epTagType = (ep: any) => {
  const map: Record<string, string> = {
    prepped: 'warning',
    review_required: 'warning',
    image_ready: '',
    composed: 'success',
    done: 'success',
  }
  return map[ep.status] || 'info'
}

async function loadProjects() {
  loadingProjects.value = true
  try {
    projects.value = await api.get('/projects')
  } finally {
    loadingProjects.value = false
  }
}

async function refreshPortraitHint(
  projectId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  try {
    const st: any = await getPortraitStatus(projectId)
    if (referenceCoordinator.isCurrentProject(projectRequest)) {
      portraitHint.value = st.recommend_before_images
        ? `${st.missing?.length ?? 0} 个角色缺少立绘`
        : '角色立绘已齐'
    }
  } catch {
    if (referenceCoordinator.isCurrentProject(projectRequest)) portraitHint.value = ''
  }
}

async function loadDashboard(
  projectId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  try {
    const all: any = await getComicDashboard(projectId)
    if (!referenceCoordinator.isCurrentProject(projectRequest)) return
    const row = (all.projects || []).find((x: any) => x.project_id === projectId)
    dashboard.value = row
      ? {
          episode_count: row.episode_count,
          composed_count: row.composed_count,
          average_delivery_score: row.average_delivery_score,
          publish_ready_rate_pct:
            row.episode_count > 0
              ? Math.round((row.publish_ready_count / row.episode_count) * 1000) / 10
              : 0,
        }
      : {
          episode_count: episodes.value.length,
          composed_count: 0,
          average_delivery_score: all.average_delivery_score,
          publish_ready_rate_pct: all.publish_ready_rate_pct,
        }
  } catch {
    if (referenceCoordinator.isCurrentProject(projectRequest)) dashboard.value = null
  }
}

function pushLog(message: string) {
  pipelineLogs.value.push({
    time: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
    message,
  })
  pipelineLogs.value = pipelineLogs.value.slice(-40)
}

async function confirmComicAction(action: ConfirmableComicAction, ep?: any) {
  const copy = confirmCopy[action]
  const target = ep
    ? `对象：第 ${ep.episode_number} 集 · ${ep.title || '未命名'}`
    : selected.value
      ? `对象：${selected.value.title}`
      : ''
  try {
    await ElMessageBox.confirm(
      target ? `${copy.message}\n\n${target}` : copy.message,
      copy.title,
      {
        type: 'warning',
        confirmButtonText: '确认执行',
        cancelButtonText: '取消',
        distinguishCancelAndClose: true,
      },
    )
    return true
  } catch {
    return false
  }
}

async function loadEpisodeScript(
  ep: any,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  if (!ep) {
    episodeScript.value = null
    return
  }
  loadingScript.value = true
  try {
    const script = await api.get(
      `/projects/${projectRequest.projectId}/episodes/${ep.episode_number}`,
    )
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === ep.id
    ) episodeScript.value = script
  } catch {
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === ep.id
    ) episodeScript.value = null
  } finally {
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === ep.id
    ) loadingScript.value = false
  }
}

async function loadEpisodeStoryboards(
  epId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  loadingStoryboards.value = true
  try {
    const storyboards = await getComicStoryboards(epId)
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === epId
    ) storyboardData.value = storyboards
  } catch {
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === epId
    ) storyboardData.value = { shots: [] }
  } finally {
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === epId
    ) loadingStoryboards.value = false
  }
}

async function refreshWorkbench(
  ep = selectedEpisode.value,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!ep || !referenceCoordinator.isCurrentProject(projectRequest)) return
  await Promise.all([
    loadEpisodeScript(ep, projectRequest),
    loadEpisodeStoryboards(ep.id, projectRequest),
    loadQuality(ep, projectRequest),
  ])
}

async function onEpisodeChange(
  epId: number,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  const ep = episodes.value.find((e) => e.id === epId)
  if (!ep) return
  const projectId = selectedProjectId.value
  const restoreVideo = isCurrentEpisodeQuery(projectId, epId) && route.query.tab === 'video'
  stopAutopilotPoll()
  Object.assign(autopilotTask, { progress: 0, status: '', message: '', error: '' })
  autopilotClipItems.value = []
  const history: any = await api.get(`/comic/episodes/${epId}/latest-task`)
  if (selectedProjectId.value !== projectId || selectedEpisodeId.value !== epId) return
  const task = history.task
  if (!['running', 'pending'].includes(task?.status) && busy[ep.id] === 'autopilot') {
    busy[ep.id] = ''
  }
  if (task) {
    autopilotClipItems.value = task.result?.clips?.items || []
    Object.assign(autopilotTask, { progress: task.progress, status: task.status, message: task.message, error: task.error || '', depth: task.depth })
    if (['running', 'pending'].includes(task.status)) {
      busy[ep.id] = 'autopilot'
      await pollComicAutopilotTask(task.task_id, ep)
    }
    const url = task.result?.compose?.video_url || task.result?.video_url
    if (url) videos[ep.id] = url
  }
  if (selectedProjectId.value !== projectId || selectedEpisodeId.value !== epId) return
  await router.replace({
    query: { ...route.query, project: String(projectId), episode: String(epId), tab: restoreVideo ? 'video' : undefined },
  })
  if (selectedProjectId.value !== projectId || selectedEpisodeId.value !== epId) return
  workbenchTab.value = restoreVideo ? 'video' : (ep.has_script ? 'script' : 'storyboards')
  await refreshWorkbench(ep, projectRequest)
}

async function onProjectSelectChange(id: number | null) {
  if (!id) {
    referenceCoordinator.clearProject()
    selected.value = null
    episodes.value = []
    selectedEpisodeId.value = null
    if (route.query.tab !== undefined) {
      await router.replace({ query: { ...route.query, tab: undefined } })
    }
    referenceCharacters.value = []
    referenceLoadError.value = ''
    referenceLoading.value = false
    loadingEpisodes.value = false
    loadingScript.value = false
    loadingStoryboards.value = false
    portraitBusy.value = false
    portraitHint.value = ''
    dashboard.value = null
    Object.keys(referenceBusy).forEach((key) => delete referenceBusy[Number(key)])
    Object.keys(referenceErrors).forEach((key) => delete referenceErrors[Number(key)])
    return
  }
  const p = comicProjects.value.find((x) => x.id === id)
  if (p) await selectProject(p)
}

async function selectProject(p: any, episodeId?: number) {
  const sameProjectReload = selected.value?.id === p.id
  const projectRequest = referenceCoordinator.selectProject(p.id)
  selected.value = p
  selectedProjectId.value = p.id
  episodes.value = []
  selectedEpisodeId.value = null
  referenceCharacters.value = []
  referenceLoadError.value = ''
  referenceLoading.value = false
  loadingScript.value = false
  loadingStoryboards.value = false
  portraitBusy.value = false
  portraitHint.value = ''
  dashboard.value = null
  Object.keys(referenceBusy).forEach((key) => delete referenceBusy[Number(key)])
  Object.keys(referenceErrors).forEach((key) => delete referenceErrors[Number(key)])
  episodeScript.value = null
  storyboardData.value = null
  Object.keys(quality).forEach((k) => delete quality[Number(k)])
  loadingEpisodes.value = true
  if (sameProjectReload) loadProjectComposedVideos(p.id, projectRequest)
  try {
    let loadedEpisodes: any[]
    try {
      loadedEpisodes = await api.get(`/projects/${p.id}/episodes`) as any[]
    } catch (error) {
      if (referenceCoordinator.isCurrentProject(projectRequest)) throw error
      return
    }
    if (!referenceCoordinator.isCurrentProject(projectRequest)) return
    episodes.value = loadedEpisodes
    await Promise.all([
      loadReferenceGroups(p.id, projectRequest),
      refreshPortraitHint(p.id, projectRequest),
      loadDashboard(p.id, projectRequest),
      loadProduction(projectRequest),
    ])
    if (!referenceCoordinator.isCurrentProject(projectRequest)) return
    applyProductionToCompose()
    const firstWithScript = episodes.value.find((e) => e.id === episodeId) || episodes.value.find((e) => e.has_script) || episodes.value[0]
    if (firstWithScript && selectedEpisodeId.value === null) {
      selectedEpisodeId.value = firstWithScript.id
      await onEpisodeChange(firstWithScript.id, projectRequest)
    }
  } finally {
    if (referenceCoordinator.isCurrentProject(projectRequest)) loadingEpisodes.value = false
  }
}

async function runCurrentPipelineStep() {
  const ep = selectedEpisode.value
  if (!ep) return
  if (pipelineDepth.value === 'full') {
    await runAutopilot(ep)
    return
  }
  await runStep(ep, pipelineDepth.value)
}

function applyProductionToCompose() {
  composeOpts.profile = (productionForm.default_profile as 'publish' | 'preview') || 'publish'
  composeOpts.use_transitions = productionForm.use_transitions
  composeOpts.multi_voice = productionForm.multi_voice
  composeOpts.use_parallax = productionForm.use_parallax
  composeOpts.include_bgm = productionForm.include_bgm
  composeOpts.burn_subtitles = productionForm.burn_subtitles
}

async function openProductionDialog() {
  const configs: any = await api.get('/settings/ai-configs')
  videoModels.value = configs.filter((item: any) => item.service_type === 'video')
  textModels.value = configs.filter((item: any) => item.service_type === 'text')
  showProductionDialog.value = true
}

async function loadProduction(projectRequest = referenceCoordinator.currentProjectToken()) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  let res: any
  try {
    res = await getComicProduction(projectRequest.projectId)
  } catch (error) {
    if (referenceCoordinator.isCurrentProject(projectRequest)) throw error
    return
  }
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  const p = res.comic_production || {}
  Object.assign(productionForm, {
    video_config_id: p.video_config_id ?? null,
    admission_wait_minutes: p.admission_wait_minutes ?? 0,
    text_config_id: p.text_config_id ?? null,
    target: p.target ?? 'comic',
    default_profile: p.default_profile ?? 'publish',
    use_transitions: p.use_transitions ?? true,
    multi_voice: p.multi_voice ?? true,
    use_parallax: p.use_parallax ?? false,
    include_bgm: p.include_bgm ?? true,
    burn_subtitles: p.burn_subtitles ?? true,
    skip_existing_images: p.skip_existing_images ?? true,
  })
}

async function saveProduction() {
  if (!selected.value) return
  productionSaving.value = true
  try {
    await saveComicProduction(selected.value.id, { ...productionForm })
    ElMessage.success('制片预设已保存')
    applyProductionToCompose()
    showProductionDialog.value = false
  } finally {
    productionSaving.value = false
  }
}

function stopAutopilotPoll() {
  if (autopilotPollTimer) {
    clearInterval(autopilotPollTimer)
    autopilotPollTimer = null
  }
}

function syncStoryFindingsIntoQuality(episodeId: number, findings: unknown) {
  const displayFindings = displayStoryFindings(findings)
  if (!displayFindings.length) return
  const current = quality[episodeId] || {}
  quality[episodeId] = {
    ...current,
    story_quality: {
      ...(current.story_quality || {}),
      findings: displayFindings.map((finding: any) => ({ ...finding })),
    },
  }
}

async function applyComicAutopilotResult(res: any, ep: any) {
  const outcome = classifyComicAutopilotResult(res)
  syncStoryFindingsIntoQuality(ep.id, outcome.storyFindings)
  if (outcome.stopped) {
    autopilotTask.status = 'review_required'
    autopilotTask.progress = 100
    autopilotTask.message = outcome.message
    ep.status = 'review_required'
    ElMessage.warning(outcome.message)
  } else {
    autopilotTask.status = outcome.reviewRequired ? 'review_required' : 'done'
    autopilotTask.message = outcome.message
    if (outcome.videoUrl) {
      videos[ep.id] = outcome.videoUrl
      workbenchTab.value = 'video'
    }
    if (outcome.episodeStatus === 'review_required') {
      ep.status = 'review_required'
    } else if (outcome.videoUrl) {
      ep.status = 'composed'
    } else if (Array.isArray(res.steps) && res.steps.includes('prep')) {
      ep.status = 'prepped'
    }
    if (outcome.reviewRequired || outcome.storyFindings.length) {
      ElMessage.warning(outcome.message)
    } else {
      ElMessage.success(outcome.message)
    }
    if (res.warnings?.length) ElMessage.warning(res.warnings[0])
  }
  await refreshWorkbench()
  if (selected.value) await loadDashboard(selected.value.id)
  return outcome
}

async function pollComicAutopilotTask(taskId: string, ep: any) {
  stopAutopilotPoll()
  const timer = setInterval(async () => {
    try {
      const t: any = await getComicTask(taskId)
      if (selectedEpisodeId.value !== ep.id || autopilotPollTimer !== timer) return
      autopilotTask.progress = t.progress ?? 0
      autopilotTask.status = t.status
      autopilotTask.depth = t.depth
      autopilotTask.message = t.message || t.status
      autopilotClipItems.value = t.result?.clips?.items || []
      if (t.status === 'done') {
        stopAutopilotPoll()
        const res = t.result || {}
        await applyComicAutopilotResult(res, ep)
        busy[ep.id] = ''
      } else if (t.status === 'failed') {
        stopAutopilotPoll()
        const errMsg = t.error || '一键制片失败'
        autopilotTask.error = errMsg
        ElMessage.error(errMsg)
        busy[ep.id] = ''
      }
    } catch {
      /* keep polling */
    }
  }, 2000)
  autopilotPollTimer = timer
}

async function loadQuality(
  ep: any,
  projectRequest = referenceCoordinator.currentProjectToken(),
) {
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  let q: any
  try {
    q = await getComicQuality(ep.id)
  } catch (error) {
    if (
      referenceCoordinator.isCurrentProject(projectRequest)
      && selectedEpisodeId.value === ep.id
    ) throw error
    return
  }
  if (
    !referenceCoordinator.isCurrentProject(projectRequest)
    || selectedEpisodeId.value !== ep.id
  ) return
  quality[ep.id] = q
  if (q?.stats?.has_exported_video && !videos[ep.id]) {
    videos[ep.id] = comicEpisodeVideoUrl(ep.id)
  }
}

async function ensurePortraits() {
  if (!selected.value) return
  if (!(await confirmComicAction('portraits'))) return
  const projectRequest = referenceCoordinator.currentProjectToken()
  if (!referenceCoordinator.isCurrentProject(projectRequest)) return
  portraitBusy.value = true
  try {
    const res: any = await generatePortraits(projectRequest.projectId)
    if (!referenceCoordinator.isCurrentProject(projectRequest)) return
    ElMessage.success(`已生成 ${res.generated} 张立绘，跳过 ${res.skipped}`)
    await Promise.all([
      refreshPortraitHint(projectRequest.projectId, projectRequest),
      loadReferenceGroups(projectRequest.projectId, projectRequest),
    ])
  } finally {
    if (referenceCoordinator.isCurrentProject(projectRequest)) portraitBusy.value = false
  }
}

async function syncBible() {
  if (!selected.value) return
  if (!(await confirmComicAction('bible'))) return
  bibleBusy.value = true
  try {
    const res: any = await syncBibleFromCharacters(selected.value.id)
    const n = res.bible?.characters?.length ?? 0
    bibleHint.value = `圣经已同步（${n} 人）`
    ElMessage.success(`角色圣经已同步，${n} 条人设`)
  } catch (e: any) {
    ElMessage.error(e?.message || '同步失败')
  } finally {
    bibleBusy.value = false
  }
}

async function repairPrep(ep: any) {
  if (!(await confirmComicAction('repair', ep))) return
  busy[ep.id] = 'repair'
  try {
    const res: any = await repairComicPrep(ep.id, { rebuild_image_prompts: true })
    ElMessage.success(`已修复 ${res.repaired ?? res.shots ?? 0} 镜 prompt`)
    await loadQuality(ep)
  } catch (e: any) {
    ElMessage.error(e?.message || '修复失败，请先拆分镜')
  } finally {
    busy[ep.id] = ''
  }
}

async function selectNativeVoice(shot: any, reset = false) {
  const epId = selectedEpisodeId.value
  if (!epId) return
  const path = `/comic/episodes/${epId}/shots/${shot.shot_number}/native-dialogue`
  try {
    if (reset) {
      await api.put(path, null)
    } else {
      const info: any = await api.get(path)
      const current = shot.motion?.native_dialogue
      const start = current?.sha256 === info.sha256 ? current.start : Math.max(0, info.windows[0][0] - 0.07)
      const end = current?.sha256 === info.sha256 ? current.end : Math.min(info.duration, info.windows[info.windows.length - 1][1] + 0.07)
      const message = h('div', [
        h('video', { src: info.video_url, controls: true, preload: 'metadata', style: 'width:100%' }),
        h('p', `分镜台词：“${info.dialogue}”`),
        h('p', '听看发言人、台词和背景声，输入要保留的起止秒数。'),
      ])
      const range = (value: string) => value.trim().split(/\s*[-–—]\s*/).map(Number)
      const result = await ElMessageBox.prompt(message, `镜 ${shot.shot_number} · 同期对白`, {
        inputValue: `${start.toFixed(2)}–${end.toFixed(2)}`,
        confirmButtonText: '采用这段原声', cancelButtonText: '取消',
        inputValidator: (value: string) => {
          const times = range(value)
          return (times.length === 2 && times[0] >= 0 && times[1] > times[0] && times[1] <= info.duration + 0.01) || '请输入有效区间，例如 1.20–2.60'
        },
      }).catch(() => null)
      if (!result) return
      const [first, last] = range(result.value)
      await api.put(path, { sha256: info.sha256, dialogue: info.dialogue, start: first, end: last })
    }
    shot.audio_url = null
    if (epId === selectedEpisodeId.value) await refreshWorkbench()
  } catch (err: any) {
    ElMessage.error(err?.response?.data?.detail || err?.message || '原声选区保存失败')
  }
}

async function previewVoice(shot: any) {
  const response: any = await api.post(`/comic/episodes/${selectedEpisodeId.value}/shots/${shot.shot_number}/voice-preview`)
  shot.audio_url = response.audio_url
}

async function editShotSeconds(shot: any) {
  const epId = selectedEpisodeId.value
  const result = await ElMessageBox.prompt('输入从动作视频开头保留的秒数。对白较长时会保留至说完。', `镜 ${shot.shot_number} · 剪辑长度`, {
    inputValue: String(shot.motion?.edit_seconds ?? Math.max(0.8, Math.min(5, shot.duration || 5))),
    confirmButtonText: '保存', cancelButtonText: '返回',
    inputValidator: value => (Number(value) >= 0.8 && Number(value) <= 5) || '请输入 0.8 到 5 之间的秒数',
  }).catch(() => null)
  if (!result || !epId) return
  try {
    await api.put(`/comic/episodes/${epId}/shots/${shot.shot_number}/direction`, { edit_seconds: Number(result.value) })
    if (epId === selectedEpisodeId.value) await refreshWorkbench()
  } catch (err: any) {
    ElMessage.error(err?.response?.data?.detail || '镜头剪辑长度保存失败')
  }
}

async function editVoiceRate(shot: any) {
  const epId = selectedEpisodeId.value
  const result = await ElMessageBox.prompt('设置本句对白的播放速率，1 倍为原录音。', `镜 ${shot.shot_number} · 对白语速`, {
    inputValue: String(shot.motion?.voice_rate ?? 1),
    confirmButtonText: '保存', cancelButtonText: '返回',
    inputValidator: value => (Number(value) >= 0.8 && Number(value) <= 1.25) || '请输入 0.8 到 1.25 之间的倍数',
  }).catch(() => null)
  if (!result || !epId) return
  await api.put(`/comic/episodes/${epId}/shots/${shot.shot_number}/direction`, { voice_rate: Number(result.value) })
  if (epId === selectedEpisodeId.value) await refreshWorkbench()
}

async function editVoiceStart(shot: any) {
  const result = await ElMessageBox.prompt('从本镜开始到开口的秒数（0–10）', '对白起点', {
    inputValue: String(shot.motion?.voice_start ?? 0.1),
    inputValidator: value => value.trim() !== '' && Number.isFinite(Number(value)) && Number(value) >= 0 && Number(value) <= 10,
  }).catch(() => null)
  if (!result) return
  await api.put(`/comic/episodes/${selectedEpisodeId.value}/shots/${shot.shot_number}/direction`, {
    description: shot.description, voice_start: Number(result.value),
  })
  await refreshWorkbench()
}

async function editDialogueCut(shot: any) {
  const epId = selectedEpisodeId.value
  const start = Number(shot.motion?.native_dialogue?.start ?? shot.motion?.voice_start ?? 0.12)
  const result = await ElMessageBox.prompt('输入从本镜开头到切换画面的秒数，台词会继续到下一镜。留空并保存可取消切点。', `镜 ${shot.shot_number} · 跨镜对白`, {
    inputValue: String(shot.motion?.dialogue_cut_at ?? ''),
    confirmButtonText: '保存', cancelButtonText: '返回',
    inputValidator: value => {
      const input = (value ?? '').trim()
      if (!input) return true
      const cut = Number(input)
      return (Number.isFinite(cut) && cut > start && cut <= 10) || `请输入晚于开口时间 ${start} 秒、且不超过 10 秒的切点`
    },
  }).catch(() => null)
  if (!result || !epId) return
  const input = (result.value ?? '').trim()
  const cut = input ? Number(input) : null
  try {
    await api.put(`/comic/episodes/${epId}/shots/${shot.shot_number}/direction`, { dialogue_cut_at: cut })
  } catch {
    return  // API 拦截器会显示服务端返回的镜号和原因。
  }
  if (selectedEpisodeId.value === epId) {
    shot.motion = { ...shot.motion, dialogue_cut_at: cut }
    await refreshWorkbench()
  }
}

async function editPerformance(shot: any) {
  const edited = await ElMessageBox.prompt('保留当前首帧，描述接下来应看到的动作。保存后可重做此镜视频。', '表演动作', {
    inputType: 'textarea', inputValue: shot.motion?.performance_direction || shot.description,
  }).catch(() => null)
  if (!edited) return
  await api.put(`/comic/episodes/${selectedEpisodeId.value}/shots/${shot.shot_number}/direction`, {
    description: shot.description, performance_direction: edited.value,
  })
  await refreshWorkbench()
}

async function editDirection(shot: any) {
  const ep = selectedEpisode.value
  if (!ep) return
  const edited = await ElMessageBox.prompt('描述人物站位、表情和道具动作。保存后可重新生成此镜。', '镜头调度', {
    inputType: 'textarea', inputValue: shot.description, confirmButtonText: '保存', cancelButtonText: '取消',
  }).catch(() => null)
  if (!edited) return
  await api.put(`/comic/episodes/${ep.id}/shots/${shot.shot_number}/direction`, { description: edited.value })
  await refreshWorkbench()
}
async function createComicProject() {
  if (!form.value.title) return ElMessage.warning('请输入剧名')
  creating.value = true
  try {
    const genreMap: Record<string, string> = {
      xuanhuan: '玄幻仙侠',
      dushi: '都市职场',
      tianping: '甜宠恋爱',
      xuanyi: '悬疑推理',
      gufeng_tianyuan: '古风田园',
      songdai_duanju: '宋代剧集',
      wuxia_combat: '武侠打斗',
    }
    const payload = {
      title: form.value.title,
      opening_story: form.value.opening_story,
      landscape_drama: form.value.landscape_drama,
      reuse_landscape_models: form.value.reuse_landscape_models,
      target_seconds: form.value.target_seconds,
      genre: genreMap[form.value.recipe_name] || form.value.genre || '未分类',
      total_episodes: form.value.total_episodes,
      production_mode: form.value.production_mode,
      recipe_name: form.value.recipe_name || null,
    }
    const created: any = await api.post('/projects', payload)
    if (form.value.recipe_name) {
      localStorage.setItem('comic_last_recipe', form.value.recipe_name)
    }
    ElMessage.success(created.model_source ? `已创建项目，模型沿用《${created.model_source}》，可在制片预设调整` : '漫剧项目已创建')
    showCreateDialog.value = false
    form.value.title = ''
    form.value.opening_story = ''
    await loadProjects()
    await selectProject(created)
  } finally {
    creating.value = false
  }
}

async function runAutopilot(ep: any, resume = false) {
  if (!(await confirmComicAction('autopilot', ep))) return
  const depth: AutopilotDepth = resume ? autopilotTask.depth : 'full'
  autopilotTask.depth = depth
  busy[ep.id] = 'autopilot'
  autopilotTask.progress = 0
  autopilotTask.message = '启动中…'
  autopilotTask.status = 'pending'
  autopilotTask.error = ''
  autopilotClipItems.value = []
  // 强制走后台任务模式（这样可以显示进度条）
  const body = {
    depth,
    skip_existing_images: resume || productionForm.skip_existing_images,
    profile: composeOpts.profile,
    burn_subtitles: composeOpts.burn_subtitles,
    include_bgm: composeOpts.include_bgm,
    use_transitions: composeOpts.use_transitions,
    multi_voice: composeOpts.multi_voice,
    use_parallax: composeOpts.use_parallax,
    async_run: true,
  }
  try {
    const res: any = await runComicAutopilot(ep.id, body)
    if (res.task_id) {
      autopilotTask.message = '后台制片中…'
      await pollComicAutopilotTask(res.task_id, ep)
      return
    }
    // 兜底：同步模式（async_run 不生效）
    await applyComicAutopilotResult(res, ep)
  } catch (e: any) {
    autopilotTask.status = 'failed'
    autopilotTask.message = e?.response?.data?.detail || e?.message || '一键制片失败'
    ElMessage.error(autopilotTask.message)
  } finally {
    busy[ep.id] = ''
  }
}

async function checkRelease(ep: any) {
  busy[ep.id] = 'release'
  try {
    const r: any = await checkEpisodeRelease(ep.id)
    if (r.ready) ElMessage.success('发布检查通过')
    else ElMessage.warning((r.issues || []).join('；') || '尚未可发布')
    await loadQuality(ep)
  } catch (e: any) {
    ElMessage.error(e?.message || '发布检查失败')
  } finally {
    busy[ep.id] = ''
  }
}

async function runStep(ep: any, step: 'prep' | 'images' | 'compose') {
  if (!(await confirmComicAction(step, ep))) return
  busy[ep.id] = step
  try {
    let res: any
    if (step === 'prep') {
      res = await prepComicEpisode(ep.id)
      syncStoryFindingsIntoQuality(ep.id, res.story_quality?.findings)
      if (res.review_required || res.stopped || res.episode_status === 'review_required') {
        ep.status = 'review_required'
        ElMessage.warning(
          res.stopped ? '故事结构未通过，待人工复核' : '拆分镜完成，本集仍待人工复核',
        )
        pushLog(`拆分镜完成：${res.shots} 镜 · 待人工复核`)
      } else {
        ElMessage.success(`拆出 ${res.shots} 个分镜`)
        ep.status = 'prepped'
        pushLog(`拆分镜完成：${res.shots} 镜`)
      }
      workbenchTab.value = 'storyboards'
    } else if (step === 'images') {
      res = await generateComicImages(ep.id)
      if (applyGateBlock(res)) {
        ElMessage.error('质量门禁拦截：本集 0 张图、0 费用，原因见下方')
        pushLog('出图被质量门禁拦下：0 张，未产生费用')
      } else {
        ElMessage.success(`生成 ${res.generated} 张分镜图`)
        if (res.warnings?.length) ElMessage.warning(res.warnings[0])
        ep.status = 'image_ready'
        workbenchTab.value = 'storyboards'
        pushLog(`出图完成：${res.generated} 张`)
      }
    } else {
      res = await composeComicEpisode(ep.id, { ...composeOpts })
      if (applyGateBlock(res)) {
        ElMessage.error('质量门禁拦截：本集未合成、0 费用，原因见下方')
        pushLog('合成被质量门禁拦下：未产出成片')
      } else {
        if (res.warning) ElMessage.warning(res.warning)
        const feat = res.features ? ` · 转场${res.used_transitions ? '开' : '关'}` : ''
        ElMessage.success((res.warning ? '合成完成（无配音）' : '合成完成') + feat)
        ep.status = 'composed'
        videos[ep.id] = res.video_url
        workbenchTab.value = 'video'
        pushLog('合成完成')
      }
    }
    await refreshWorkbench()
  } finally {
    busy[ep.id] = ''
  }
}

const loadingPage = ref(true)
const pageError = ref('')
const pageErrorStack = ref('')

function setPageError(err: any, context = '') {
  const msg = err?.message || err?.toString() || String(err)
  pageError.value = `${context}${context ? '：' : ''}${msg}`
  pageErrorStack.value = err?.stack
    ? err.stack
    : (typeof err === 'object' ? JSON.stringify(err, null, 2) : String(err))
  console.error('[ComicStudio]', context, err)
}

async function retryPageInit() {
  pageError.value = ''
  pageErrorStack.value = ''
  loadingPage.value = true
  try {
    await loadProjects()
  } catch (e: any) {
    setPageError(e, '重新加载项目失败')
  } finally {
    loadingPage.value = false
  }
}

// 捕获任何渲染期异常，避免页面整片空白
onErrorCaptured((err: any) => {
  setPageError(err, '渲染异常')
  return false // 不冒泡，防止整个 app 崩
})

onMounted(async () => {
  loadRecipes()
  form.value.recipe_name = localStorage.getItem('comic_last_recipe') || ''
  try {
    await loadProjects()
    const project = projects.value.find(p => p.id === Number(route.query.project))
    if (project) await selectProject(project, Number(route.query.episode))
  } catch (e: any) {
    setPageError(e, '加载项目失败')
  } finally {
    loadingPage.value = false
  }
})
onUnmounted(stopAutopilotPoll)
</script>

<style scoped>
.recipe-hint {
  margin-top: 8px;
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.comic-studio {
  min-width: 0;
}
.page-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.page-head h2 {
  margin: 0;
  font-size: 24px;
}
.portrait-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}
.portrait-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.dashboard-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 16px 24px;
  margin-bottom: 12px;
  padding: 12px 14px;
  background: var(--el-fill-color-blank);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}
.proj-export-link {
  font-size: 13px;
  color: var(--el-color-primary);
  margin-left: auto;
}
.task-progress {
  margin-bottom: 12px;
}
.clip-progress-detail {
  margin: 8px 0;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.clip-progress-detail summary {
  cursor: pointer;
}
.task-msg {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-left: 8px;
}
.timeline-panel {
  margin-top: 10px;
  padding: 8px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}
.compose-opts {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  padding: 8px 12px;
  background: var(--el-fill-color-light);
  border-radius: 8px;
  font-size: 13px;
}
.opts-label {
  font-weight: 600;
  color: var(--el-text-color-regular);
}
.meta-line {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin: 4px 0 0;
}
.quality-panel {
  margin: 8px 0;
  max-width: 420px;
}
.issue-list {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 12px;
}
.issue-list.block {
  color: var(--el-color-danger);
}
.issue-list.warn {
  color: var(--el-color-warning);
}
.subtitle {
  margin: 4px 0 0;
  color: #999;
  font-size: 13px;
}
.body {
  margin-top: 16px;
}
.mt-8 {
  margin-top: 8px;
}
.panel-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-weight: 600;
}
.depth-group {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.asset-bar,
.step-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}
.compose-opts.compact {
  margin-bottom: 8px;
  padding: 6px 10px;
}
.dashboard-mini {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--el-border-color-lighter);
}
.pipeline-steps {
  margin: 16px 0 20px;
}
.workbench-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.quality-panel.wide {
  max-width: none;
  margin-bottom: 16px;
}
.story-findings {
  display: grid;
  gap: 8px;
  margin-top: 10px;
}
.story-finding {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  color: var(--el-text-color-regular);
  line-height: 1.5;
}
.story-finding .el-tag {
  flex: none;
  margin-top: 1px;
}
.gate-block {
  margin: 12px 0;
  padding: 12px 14px;
  border: 1px solid var(--el-color-danger-light-5);
  border-left: 3px solid var(--el-color-danger);
  border-radius: 8px;
  background: var(--el-color-danger-light-9);
}
.gate-block-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.gate-block-title {
  font-weight: 600;
  color: var(--el-color-danger-dark-2);
}
.gate-block-score {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.gate-block-list {
  margin: 10px 0 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.gate-block-list li {
  font-size: 13px;
  line-height: 1.6;
  color: var(--el-text-color-regular);
}
.gate-block-repair {
  display: block;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.workbench-tabs {
  min-height: 320px;
}
.script-body {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
  line-height: 1.65;
  max-height: 480px;
  overflow: auto;
  margin: 0;
  padding: 12px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}
.shot-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-height: 520px;
  overflow: auto;
}
.shot-card {
  display: flex;
  gap: 12px;
  padding: 10px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}
.shot-thumb {
  width: 88px;
  flex-shrink: 0;
  aspect-ratio: 9/16;
  border-radius: 6px;
  overflow: hidden;
  background: #111;
}
.shot-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.shot-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: #888;
  font-size: 12px;
}
.shot-meta {
  flex: 1;
  min-width: 0;
}
.shot-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.shot-time {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}
.shot-desc {
  font-size: 12px;
  margin: 6px 0 0;
  color: var(--el-text-color-regular);
}
.shot-desc.muted {
  color: var(--el-text-color-secondary);
}
.shot-dialogue {
  font-size: 12px;
  margin: 4px 0 0;
  color: var(--el-color-primary);
}
.episode-player {
  width: 100%;
  max-width: 360px;
  border-radius: 8px;
  background: #000;
}
.log-box {
  margin-top: 16px;
  padding: 10px 12px;
  background: var(--el-fill-color-light);
  border-radius: 8px;
  font-size: 12px;
}
.log-title {
  font-weight: 600;
  margin-bottom: 6px;
}
.log-line {
  color: var(--el-text-color-secondary);
  line-height: 1.5;
}
.log-time {
  color: var(--el-text-color-placeholder);
  margin-right: 6px;
}
.provider-hint {
  margin-top: 14px;
}
.reference-panel {
  margin-top: 16px;
}
.reference-panel-hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  font-weight: 400;
}
.reference-group-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 520px), 1fr));
  gap: 12px;
}
.reference-character-card {
  min-width: 0;
  padding: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-blank);
}
.reference-character-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}
.reference-role {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.reference-portrait-note {
  margin: 0 0 10px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.reference-portrait-note a {
  color: var(--el-color-primary);
}
.reference-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 9px 12px;
}
.reference-field {
  min-width: 0;
}
.reference-field > span {
  display: block;
  margin-bottom: 4px;
  color: var(--el-text-color-regular);
  font-size: 12px;
}
.reference-field-wide {
  grid-column: 1 / -1;
}
.reference-error {
  margin-top: 8px;
  color: var(--el-color-danger);
  font-size: 12px;
  word-break: break-word;
}
.reference-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 10px;
}
.page-error {
  margin-bottom: 16px;
}
.page-error-stack {
  margin: 8px 0;
  padding: 10px;
  background: rgba(255, 255, 255, 0.6);
  border-radius: 4px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 200px;
  overflow: auto;
  color: #5b1d1d;
}
.page-loading {
  padding: 24px;
  background: #fff;
  border-radius: 8px;
  margin-bottom: 16px;
}
.panel {
  margin-bottom: 20px;
}
.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.proj-item {
  padding: 12px 14px;
  border-radius: 8px;
  cursor: pointer;
  transition: background 0.2s;
}
.proj-item:hover {
  background: #f5f7fa;
}
.proj-item.active {
  background: #ecf5ff;
}
.proj-title {
  font-weight: 600;
}
.proj-meta {
  margin-top: 4px;
  color: #999;
  font-size: 12px;
}
.hint {
  margin-bottom: 16px;
}
.ep-row {
  padding: 14px 0;
  border-bottom: 1px solid #f0f0f0;
}
.ep-info {
  display: flex;
  align-items: center;
  gap: 10px;
}
.ep-no {
  font-weight: 600;
}
.ep-name {
  color: #666;
  flex: 1;
}
.ep-actions {
  margin-top: 10px;
  display: flex;
  gap: 8px;
}
.ep-video {
  margin-top: 12px;
}
.ep-video video {
  width: 240px;
  max-width: 100%;
  border-radius: 8px;
  background: #000;
}

/* 任务进度条下的错误展示区 */
.task-error {
  margin-top: 10px;
  padding: 12px 14px;
  background: #fef0f0;
  border: 1px solid #fbc4c4;
  border-radius: 8px;
  color: #c45656;
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.task-error .el-icon {
  font-size: 20px;
  color: #f56c6c;
  flex-shrink: 0;
  margin-top: 2px;
}
.task-error-body {
  flex: 1;
  min-width: 0;
}
.task-error-title {
  font-weight: 600;
  font-size: 14px;
  color: #c45656;
  margin-bottom: 4px;
}
.task-error-detail {
  font-size: 13px;
  color: #6e3535;
  word-break: break-all;
  white-space: pre-wrap;
  max-height: 160px;
  overflow-y: auto;
  background: rgba(255, 255, 255, 0.6);
  padding: 8px;
  border-radius: 4px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.task-error-actions {
  margin-top: 8px;
  display: flex;
  gap: 8px;
}

/* 本项目所有集历史成片 */
.all-eps-section {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px solid #ebeef5;
}
.section-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  font-weight: 600;
  color: #303133;
  margin-bottom: 12px;
}
.all-eps-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: 12px;
}
.all-ep-card {
  background: #fff;
  border: 1px solid #ebeef5;
  border-radius: 8px;
  overflow: hidden;
  cursor: pointer;
  transition: box-shadow 0.2s, transform 0.2s, border-color 0.2s;
}
.all-ep-card:hover {
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.1);
  transform: translateY(-2px);
  border-color: #409eff;
}
.all-ep-card.active {
  border-color: #409eff;
  box-shadow: 0 0 0 2px rgba(64, 158, 255, 0.2);
}
.all-ep-video {
  width: 100%;
  height: 200px;
  object-fit: cover;
  background: #000;
  display: block;
}
.all-ep-info {
  padding: 8px 10px;
}
.all-ep-num {
  font-size: 13px;
  font-weight: 500;
  color: #20242a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.all-ep-meta {
  margin-top: 4px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
}
.all-ep-shot-count { color: #909399; }
.dl {
  display: inline-block;
  margin-top: 6px;
  font-size: 12px;
  color: #409eff;
}

@media (max-width: 600px) {
  .reference-character-head {
    align-items: stretch;
    flex-direction: column;
  }
  .reference-fields {
    grid-template-columns: 1fr;
  }
  .reference-field-wide {
    grid-column: auto;
  }
}
</style>
