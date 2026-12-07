export interface DramaItem {
  book_id: string
  series_name: string
  abstract: string
  category_text: string
  episode_amount: number
  free_episode_count: number
  gender: number
  thumb_url: string
  platform_introduce_time: string
  on_shelf_time: string
  final_delivery_status: number
  permission_status: number
  publish_status: number
  publish_time: string
  copyright_owner: string
  douyin_nick: string
}

export interface EpisodeItem {
  item_id: string
  order: number
  chapter_name: string
  need_pay: boolean
  can_play: boolean
}

export interface DesktopStatusPayload {
  online: boolean
  machine_id: string
  machine_name: string
  mobile_count?: number
  status?: {
    changdu_logged_in?: boolean
    busy_download?: boolean
    busy_clip?: boolean
    active_task_count?: number
  }
}

export interface TaskRecord {
  task_id: string
  name: string
  book_id: string
  from_ep?: number
  to_ep?: number
  stage: string
  status_text: string
  done: boolean
  failed: boolean
  updated_at: number
}

export interface PairedSession {
  access_token: string
  session_id: string
  user_id: number
  username: string
  machine_id: string
  machine_name: string
}

export interface PlaybackState {
  paused: boolean
  ended?: boolean
  currentTime: number
  duration: number
  width: number
  height: number
  readyState: number
  playbackRate?: number
}

export interface BatchFinishedRecord {
  project_id: string
  project_name: string
  episode_count: number
  total_time: number
  ok: boolean
  error_msg: string
}

export interface BatchFinishedPayload {
  task_type: string
  task_name: string
  total_count: number
  success_count: number
  fail_count: number
  is_cancelled: boolean
  total_elapsed: number
  records: BatchFinishedRecord[]
}
