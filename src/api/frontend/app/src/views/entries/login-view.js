import { mountSurface } from '../../workspace'
import LoginView from '../LoginView.vue'

const host = document.getElementById('loginVueHost')
if (host) mountSurface(host, LoginView)
