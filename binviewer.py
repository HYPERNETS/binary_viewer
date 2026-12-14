#!/usr/bin/python3
import fnmatch
import struct
import sys
import numpy
import csv
import math

import os

from datetime import datetime, timezone

from itertools import zip_longest

from PyQt5 import QtWidgets, uic, QtCore, QtGui
from PyQt5.QtCore import QEvent
from PyQt5.QtGui import QStandardItemModel, QStandardItem, QKeySequence, QClipboard
from PyQt5.QtWidgets import QFileSystemModel, QTreeView, QShortcut, QApplication

import matplotlib
from matplotlib.backends.backend_qt5agg import NavigationToolbar2QT
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from matplotlib.patches import Ellipse

matplotlib.use('QT5Agg')
import matplotlib.pyplot as plt

from spectrum import Spectrum, Radiometer


IMAGE_CURSOR_STATUS_PREFIX = 'Cursor from image center:  '


class MplCanvas(FigureCanvasQTAgg):

	def __init__(self, parent=None, width=5, height=4, dpi=100):
		self.fig = plt.figure(figsize=(width, height), dpi=dpi)
		self.axes = self.fig.add_subplot(111)
		super(MplCanvas, self).__init__(self.fig)


class SearchProxyModel(QtCore.QSortFilterProxyModel):

	def setFilterRegExp(self, pattern):
		if isinstance(pattern, str):
			pattern = QtCore.QRegExp(pattern)
		super(SearchProxyModel, self).setFilterRegExp(pattern)

	def _accept_index(self, idx):
		if idx.isValid():
			text = idx.data(QtCore.Qt.DisplayRole)
			if self.filterRegExp().indexIn(text) >= 0:
				return True
			for row in range(idx.model().rowCount(idx)):
				if self._accept_index(idx.model().index(row, 0, idx)):
					return True
		return False

	def filterAcceptsRow(self, sourceRow, sourceParent):
		idx = self.sourceModel().index(sourceRow, 0, sourceParent)
		return self._accept_index(idx)

	# ignore CUR and SEQ when sorting
	def lessThan(self, left, right):
		leftData = self.sourceModel().data(left).replace('CUR', '').replace('SEQ', '')
		rightData = self.sourceModel().data(right).replace('CUR', '').replace('SEQ', '')
		return leftData < rightData


class MainWindow(QtWidgets.QMainWindow):

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		ui_path = os.path.dirname(os.path.realpath(__file__))
		uic.loadUi(os.path.join(ui_path, "mainwindow.ui"), self)

		if len(sys.argv) > 1 and sys.argv[1] == '.':
			path = os.path.join(os.getcwd(), '')
		elif len(sys.argv) == 1:
			path = '/'
		else:
			path = os.path.join(sys.argv[1], '')
		self.initUi(path)

		## hypstar_220261_wl_coefs_220105.dat, L coefs
		self.wlcoefs_v = [-3.86230580363333e-12, 1.06280450160733e-09, 3.49165721007352e-05, 0.436208228946683, 165.131629776554]
		self.wlcoefs_s = [-4.30538111771684e-10, -1.4090756944986e-06, -0.00149472890559243, 3.63649691365231, 875.424427118224]


	def px2wl(self, px, coefs):
		p = numpy.poly1d(coefs)
		return p(px)


	def initUi(self, path):
		self._dirpath = os.path.dirname(path)

		## filesystem model
		self.model = QFileSystemModel()
		self.model.setRootPath(self._dirpath)
		self.model.setFilter(QtCore.QDir.AllDirs | QtCore.QDir.NoDotAndDotDot)

		self.proxy_model = SearchProxyModel()
		self.proxy_model.setFilterRole(QtWidgets.QFileSystemModel.FileNameRole)
		self.proxy_model.setSourceModel(self.model)
		self.proxy_model.setDynamicSortFilter(True)
		self.filesystemTree.setModel(self.proxy_model)

		self.filesystemFilter.textChanged.connect(self.on_textChanged) # connect search box signal

		## hide unnecesasry columns, we care only about name
		columns = self.filesystemTree.header()
		for c in range(1, columns.count()):
			columns.setSectionHidden(c, True)

		self.filesystemTree.setAnimated(False)
		self.filesystemTree.setIndentation(20)
		self.filesystemTree.setSortingEnabled(True)

		sel_model = self.filesystemTree.selectionModel()

		## connect current changed signal
		## using current changed instead of clicked allows seleting with arrow keys on keyboard
		sel_model.currentChanged.connect(self.on_filesystemTree_currentChanged)

		self.adjust_root_index() # populate filesystem tree

		## install event filter on filesystem tree viewport for catching pressed event before selection change
		## this way the already selected sequence can be refreshed by clicking on it (e.g. when sequence is running)
		self.filesystemTree.viewport().installEventFilter(self)

		## series list model
		self.seriesListModel = QStandardItemModel(self.seriesListView)
		self.seriesListView.setModel(self.seriesListModel)
		sel_model = self.seriesListView.selectionModel()
		sel_model.currentChanged.connect(self.on_seriesList_currentChanged) # connect current changed signal
		self.selected_seq_name = None

		## spectra list model
		self.spectraListModel = QStandardItemModel(self.spectraListView)
		self.spectraListView.setModel(self.spectraListModel)
		sel_model = self.spectraListView.selectionModel()
		sel_model.currentChanged.connect(self.on_spectrumList_currentChanged) # connect current changed signal

		## clipboard and path context menus
		self.clipboard = QApplication.clipboard()
		self.filesystemTree.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
		self.filesystemTree.customContextMenuRequested.connect(self.show_filesystem_path_menu)
		self.seriesListView.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
		self.seriesListView.customContextMenuRequested.connect(self.show_series_path_menu)

		## graph area
		self.canvas = MplCanvas(self, width=5, height=4, dpi=100)
		lay = self.specHbox
		lay.addWidget(self.canvas)
		lay.setStretch(0, 1)

		## mouse cursor coordinate display on image
		self.canvas.mpl_connect(
		    'motion_notify_event',
		    self.on_image_mouse_move
		)

		self.canvas.mpl_connect(
			'axes_leave_event',
			self.on_axes_leave
		)

		## line angle display on image
		self.dragging_line = False
		self.line_artist = None
		self.line_start_x = None
		self.line_start_y = None
		self.current_tilt_angle = None

		self.canvas.mpl_connect(
			'button_press_event',
			self.on_mouse_press
		)

		self.canvas.mpl_connect(
			'button_release_event',
			self.on_mouse_release
		)

		## refresh and exit shortcuts
		self.refreshSc = QShortcut(QKeySequence('F5'), self)
		self.refreshSc.activated.connect(self.refresh_fstree)
		self.quitSc = QShortcut(QKeySequence('Ctrl+Q'), self)
		self.quitSc.activated.connect(QApplication.instance().quit)

		self.filesystemTree.expandAll()


	## filesystem tree viewport event filter
	def eventFilter(self, obj, event):
		if event.type() == QEvent.MouseButtonPress and event.button() == QtCore.Qt.LeftButton:
			index = self.filesystemTree.indexAt(event.pos())
			sel_model = self.filesystemTree.selectionModel()

			## refresh if already selected, otherwise the refresh will be handled on selectionChanged event
			if sel_model.isSelected(index) == True:
				self.on_filesystemTree_currentChanged(index)
				return False

		## pass all the other events to parent class
		return super().eventFilter(obj, event)


	def refresh_fstree(self):
		# Network mounts may not deliver local filesystem change notifications.
		self.model.setRootPath('')
		self.model.setRootPath(self._dirpath)
		self.updateSeriesList()


	def on_textChanged(self):
		regExp = QtCore.QRegExp(self.filesystemFilter.text(), QtCore.Qt.CaseInsensitive, QtCore.QRegExp.WildcardUnix)
		self.proxy_model.text = self.filesystemFilter.text().lower()
		self.proxy_model.setFilterRegExp(regExp)
		self.adjust_root_index()


	def adjust_root_index(self):
		root_index = self.model.index(self._dirpath)
		proxy_index = self.proxy_model.mapFromSource(root_index)
		self.filesystemTree.setRootIndex(proxy_index)


	def updateSeriesList(self):
		index = self.filesystemTree.currentIndex()
		if not index.isValid():
			return

		proxyIndexItem = self.proxy_model.index(index.row(), 0, index.parent())
		indexItem = self.proxy_model.mapToSource(proxyIndexItem)

		filePath = self.model.filePath(indexItem)
		self.selected_seq_filename = self.model.fileName(indexItem)

		# get list of sequences in sequence folder
		self.spectra_path = os.path.join(filePath, "RADIOMETER")

		try:
			lst = os.listdir(self.spectra_path)
			lst.sort()
		except FileNotFoundError:
			print(f"Folder does not exist: {self.spectra_path}")
			lst = []

		self.seriesList = []

		if self.showSpe.isChecked():
			self.seriesList.extend(fnmatch.filter(lst, "*.spe"))

		if self.showJpg.isChecked():
			self.seriesList.extend(fnmatch.filter(lst, "*.jpg"))

		# remember current selection (text or index)
		sel_model = self.seriesListView.selectionModel()
		current_index = sel_model.currentIndex()

		self.seriesList.sort()
		self.seriesListModel.clear() # clear series list
		for i in self.seriesList:
			itm = QStandardItem(i)
			self.seriesListModel.appendRow(itm)

		# restore selection
		sel_model = self.seriesListView.selectionModel()

		# clear canvas
		self.reset_image_interaction()
		self.canvas.fig.suptitle('') # clear title
		self.canvas.axes.cla()  # clear canvas
		self.canvas.axes.axis('off') # hide axes
		self.canvas.draw() # draw the empty canvas

		if self.selected_seq_name is not None:
			for row in range(self.seriesListModel.rowCount()):
				idx = self.seriesListModel.index(row, 0)
				if idx.data() == self.selected_seq_name:
					sel_model.setCurrentIndex(
						idx,
						QtCore.QItemSelectionModel.ClearAndSelect
					)
					break

	def reset_image_interaction(self):
		self.dragging_line = False
		self.line_artist = None
		self.current_tilt_angle = None
		self.clear_image_cursor_status()


	def draw_camera_image(self, img=None):
		if img is None:
			if not self.canvas.axes.images:
				return
			img = self.canvas.axes.images[0].get_array()

		self.reset_image_interaction()
		self.canvas.axes.cla()
		self.canvas.axes.axis('off')
		self.canvas.axes.imshow(img)

		height, width = img.shape[:2]

		# image centre
		cx = width / 2.0
		cy = height / 2.0

		# draw 2° overlay
		if self.fov2.isChecked():
			ellipse = Ellipse(
				(cx, cy),
				width=width * 2.0 / 57.0,
				height=height * 2.0 / 44.0,
				edgecolor='red',
				facecolor='none',
				linewidth=2
			)

			self.canvas.axes.add_patch(ellipse)

		# draw 5° overlay
		if self.fov5.isChecked():
			ellipse = Ellipse(
				(cx, cy),
				width=width * 5.0 / 57.0,
				height=height * 5.0 / 44.0,
				edgecolor='red',
				facecolor='none',
				linewidth=2
			)

			self.canvas.axes.add_patch(ellipse)

		self.canvas.draw()


	def camera_image_at(self, event):
		axes = self.canvas.axes
		if event.inaxes is not axes or not axes.images or event.xdata is None or event.ydata is None:
			return None

		image = axes.images[0]
		x1, x2, y1, y2 = image.get_extent()
		left, right = sorted((x1, x2))
		bottom, top = sorted((y1, y2))
		if image.get_visible() and left <= event.xdata <= right and bottom <= event.ydata <= top:
			return image
		return None


	def on_mouse_press(self, event):
		if event.button != 1 or self.camera_image_at(event) is None:
			return

		self.dragging_line = True
		self.line_start_x = event.xdata
		self.line_start_y = event.ydata

		if self.line_artist is not None:
			self.line_artist.remove()
			self.line_artist = None


	def on_mouse_release(self, event):
		if event.button != 1:
			return

		self.dragging_line = False


	def on_image_mouse_move(self, event):
		image = self.camera_image_at(event)
		if image is None:
			self.clear_image_cursor_status()
			return

		height, width = image.get_array().shape[:2]

		# image centre
		cx = width / 2.0
		cy = height / 2.0

		dx_pix = event.xdata - cx
		dy_pix = event.ydata - cy

		# convert pixel offsets to angular offsets
		dx_deg = dx_pix * 57.0 / width
		dy_deg = dy_pix * 44.0 / height

		# radial distance from centre
		r_deg = (dx_deg**2 + dy_deg**2)**0.5

		if self.dragging_line:
			if self.line_artist is not None:
				self.line_artist.remove()

			self.line_artist, = self.canvas.axes.plot(
				[self.line_start_x, event.xdata],
				[self.line_start_y, event.ydata],
				'r-',
				linewidth=2
			)

			dx = event.xdata - self.line_start_x

			#
			# image Y increases downward,
			# therefore invert dy to get normal geometry
			#
			dy = self.line_start_y - event.ydata

			# angle from vertical
			angle = abs(math.degrees(math.atan2(dx, dy)))

			if angle > 90:
				angle = 180 - angle

			self.current_tilt_angle = angle
			self.canvas.draw_idle()

		msg = (
			f"{IMAGE_CURSOR_STATUS_PREFIX}"
			f"El = {-dx_deg:+.1f}°  "
			f"Az = {-dy_deg:+.1f}°  "
			f"Distance = {r_deg:.1f}°"
		)

		if self.current_tilt_angle is not None:
			msg += f"  Tilt = {self.current_tilt_angle:.1f}°"

		self.statusBar.showMessage(msg)


	def on_axes_leave(self, event):
		self.clear_image_cursor_status()


	def clear_image_cursor_status(self):
		if self.statusBar.currentMessage().startswith(IMAGE_CURSOR_STATUS_PREFIX):
			self.statusBar.clearMessage()


	def show_filesystem_path_menu(self, pos):
		index = self.filesystemTree.indexAt(pos)
		if index.isValid():
			source_index = self.proxy_model.mapToSource(index)
			path = self.model.filePath(source_index)
			name = self.model.fileName(source_index)
			self.show_copy_menu(self.filesystemTree, pos, path, sequence_name=name)


	def show_series_path_menu(self, pos):
		index = self.seriesListView.indexAt(pos)
		if index.isValid():
			path = os.path.join(self.spectra_path, index.data(QtCore.Qt.DisplayRole))
			self.show_copy_menu(self.seriesListView, pos, path, copy_image=path.lower().endswith('.jpg'))


	def show_copy_menu(self, view, pos, path, sequence_name=None, copy_image=False):
		path = os.path.abspath(path)
		menu = QtWidgets.QMenu(view)
		menu.addAction('Copy Full Path', lambda: self.copy_to_clipboard(path))
		if sequence_name is not None:
			menu.addAction('Copy Sequence Name', lambda: self.copy_to_clipboard(sequence_name))
		if copy_image:
			menu.addAction('Copy Image', lambda: self.copy_image_to_clipboard(path))
		menu.exec_(view.viewport().mapToGlobal(pos))
		menu.deleteLater()


	def copy_to_clipboard(self, text):
		self.clipboard.setText(text, mode=QClipboard.Clipboard)
		if self.clipboard.supportsSelection():
			self.clipboard.setText(text, mode=QClipboard.Selection)
		self.statusBar.showMessage(f'Copied "{text}" to clipboard', 3000)


	def copy_image_to_clipboard(self, path):
		image = QtGui.QImage(path)
		name = os.path.basename(path)
		if image.isNull():
			self.statusBar.showMessage(f'Could not copy image "{name}"', 3000)
			return

		self.clipboard.setImage(image, mode=QClipboard.Clipboard)
		self.statusBar.showMessage(f'Copied image "{name}" to clipboard', 3000)


	@QtCore.pyqtSlot(QtCore.QModelIndex)
	def on_filesystemTree_currentChanged(self, index):
		self.updateSeriesList()


	@QtCore.pyqtSlot(QtCore.QModelIndex)
	def on_seriesList_currentChanged(self, index):
		if not index.isValid():
			return

		self.reset_image_interaction()
		self.selected_seq_name = self.seriesList[index.row()]

		## image
		if self.selected_seq_name.lower().endswith('.jpg'):
			self.spectraListModel.clear() # clear list of spectra
			self.canvas.fig.suptitle('') # clear title
			self.canvas.axes.cla()  # clear canvas
			self.canvas.axes.axis('off') # hide axes
			self.autoScaleY.setEnabled(False) # disable Y axis autoscale checkbox
			self.wlScale.setEnabled(False) # disable wavelength scale checkbox
			self.graphTitle.setEnabled(False) # disable graph title checkbox
			self.fov2.setEnabled(True) # enable 2 deg FOV checkbox
			self.fov5.setEnabled(True) # enable 5 deg FOV checkbox
			self.graphSaveButton.setEnabled(False) # disable graph save button
			self.specSaveButton.setEnabled(False) # disable spec save button

			path = os.path.join(self.spectra_path, self.selected_seq_name)
			try:
				if os.stat(path).st_size == 0:
					self.canvas.draw() # draw the empty canvas
					return
				img = matplotlib.image.imread(path)
			except (OSError, ValueError):
				self.canvas.draw()
				self.statusBar.showMessage(f'Could not open image "{self.selected_seq_name}"', 3000)
				return
			self.draw_camera_image(img)

			## header fields
			self.ts_val.clear()
			self.rad_val.setText("CAMERA")
			self.entrance_val.clear()
			self.it_val.clear()
			self.pix_count_val.setText(f"{img.shape[0]}x{img.shape[1]} ({img.shape[0] * img.shape[1] * 1e-6:.1f} MP)")
			self.temp_val.clear()
			self.x_val.clear()
			self.y_val.clear()
			self.z_val.clear()
			self.vna_val.clear()
			self.vza_val.clear()
			return

		# remember current selection (radiometer only)
		sel_model = self.spectraListView.selectionModel()
		current_index = sel_model.currentIndex()

		current_key = None
		if current_index.isValid():
			row = current_index.row()
			if 0 <= row < len(self.spectra_list):
				spec = self.spectra_list[row]
				current_key = spec.header.spectrum_type.radiometer.name

		## spectra
		with open(os.path.join(self.spectra_path, self.selected_seq_name), mode="rb") as file:
			raw = file.read()
		filesize = len(raw)
		byte_pointer = 0
		chunk_counter = 1
		self.spectra_list = []
		while filesize - byte_pointer:
			chunk_size = struct.unpack('<H', raw[byte_pointer:byte_pointer+2])[0]
			chunk_body = raw[byte_pointer:byte_pointer+chunk_size]
			spectrum = Spectrum.parse_raw(chunk_body)
			byte_pointer += chunk_size
			chunk_counter += 1
			self.spectra_list.append(spectrum)

		# rebuild spectra list
		self.spectraListModel.clear()

		for i in range(len(self.spectra_list)):
			spec = self.spectra_list[i]

			text = (
				str(i + 1) + "-" +
				str(spec.header.timestamp) + "-" +
				spec.header.spectrum_type.radiometer.name + "-" +
				spec.header.spectrum_type.optics.name
			)

			itm = QStandardItem(text)
			self.spectraListModel.appendRow(itm)

		# restore selection using first radiometer match
		sel_model = self.spectraListView.selectionModel()

		restored = False
		if current_key is not None:
			for row in range(len(self.spectra_list)):
				spec = self.spectra_list[row]
				key = spec.header.spectrum_type.radiometer.name

				if key == current_key:
					sel_model.setCurrentIndex(self.spectraListModel.index(row, 0),
						QtCore.QItemSelectionModel.SelectCurrent)
					restored = True
					break

		# fallback to first item
		if not restored and self.spectraListModel.rowCount() > 0:
			sel_model.setCurrentIndex(self.spectraListModel.index(0, 0),
				QtCore.QItemSelectionModel.SelectCurrent)


	def plot_spectrum(self):
		self.reset_image_interaction()
		self.canvas.axes.cla()  # clear canvas

		## x axis 
		if self.wlScale.isChecked():
			if (self.plotted_spec.header.spectrum_type.radiometer == Radiometer.VIS):
				self.canvas.axes.plot(self.px2wl(range(self.plotted_spec.header.pixel_count), self.wlcoefs_v), self.plotted_spec.body, 'r-')
			else:
				self.canvas.axes.plot(self.px2wl(range(self.plotted_spec.header.pixel_count), self.wlcoefs_s), self.plotted_spec.body, 'r-')
			self.canvas.axes.set_xlabel("Wavelength, nm")
		else:
			self.canvas.axes.plot(range(self.plotted_spec.header.pixel_count), self.plotted_spec.body, 'r-')
			self.canvas.axes.set_xlabel("Pixel number")

		self.canvas.axes.set_aspect("auto") # autoset aspect ratio which gets messed up by the images
		self.canvas.axes.set_ylabel("Raw DN")

		## add title to graph
		if self.graphTitle.isChecked():
			self.canvas.fig.suptitle(datetime.fromtimestamp(self.plotted_spec.header.timestamp / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
			self.canvas.axes.set_title(self.plotted_spec.header.spectrum_type.radiometer.name + " " + self.plotted_spec.header.spectrum_type.optics.name + ", " + str(self.plotted_spec.header.exposure_time) + "ms, {:.2f} °C".format(self.plotted_spec.header.temperature))
		else:
			self.canvas.fig.suptitle('')

		## autoscale y axis
		if self.autoScaleY.isChecked() == 0:
			self.canvas.axes.set_ylim([0, 65535])

		self.canvas.draw()


	@QtCore.pyqtSlot(QtCore.QModelIndex)
	def on_spectrumList_currentChanged(self, index):
		## header
		self.plotted_spec = self.spectra_list[index.row()]
		self.ts_val.setText(datetime.fromtimestamp(self.plotted_spec.header.timestamp / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
		self.rad_val.setText(self.plotted_spec.header.spectrum_type.radiometer.name)
		self.entrance_val.setText(self.plotted_spec.header.spectrum_type.optics.name)
		self.it_val.setText(str(self.plotted_spec.header.exposure_time))
		self.pix_count_val.setText(str(self.plotted_spec.header.pixel_count))
		self.temp_val.setText("{:.2f}".format(self.plotted_spec.header.temperature))
		x = self.plotted_spec.header.accel_stats.mean_x * 19.6 / 32768.0
		y = self.plotted_spec.header.accel_stats.mean_y * 19.6 / 32768.0
		z = self.plotted_spec.header.accel_stats.mean_z * 19.6 / 32768.0
		self.x_val.setText("{:.2f} ±{:.2f}".format(x, self.plotted_spec.header.accel_stats.std_x * 19.6 / 32768.0))
		self.y_val.setText("{:.2f} ±{:.2f}".format(y, self.plotted_spec.header.accel_stats.std_y * 19.6 / 32768.0))
		self.z_val.setText("{:.2f} ±{:.2f}".format(z, self.plotted_spec.header.accel_stats.std_z * 19.6 / 32768.0))

		# +X points toward nadir. The YZ projection gives the transverse magnitude.
		transverse = math.hypot(y, z)
		if x == 0 and transverse == 0:
			self.vna_val.clear()
			self.vza_val.clear()
		else:
			vna = math.degrees(math.atan2(transverse, x))
			vza = math.degrees(math.atan2(transverse, -x))
			self.vna_val.setText(f"{vna:.1f}°")
			self.vza_val.setText(f"{vza:.1f}°")

		## draw the graph
		self.plot_spectrum()

		self.autoScaleY.setEnabled(True) # enable Y axis autoscale checkbox
		self.wlScale.setEnabled(True) # enable wavelength scale checkbox
		self.graphTitle.setEnabled(True) # enable graph title checkbox
		self.fov2.setEnabled(False) # disable 2 deg FOV checkbox
		self.fov5.setEnabled(False) # disable 5 deg FOV checkbox
		self.graphSaveButton.setEnabled(True) # enable graph save button
		self.specSaveButton.setEnabled(True) # enable spec save button
		self.plotted_spectrum_number = index.row() + 1


	@QtCore.pyqtSlot(int)
	def on_autoScaleY_stateChanged(self, state):
		if state == 0:
			self.canvas.axes.set_ylim([0, 65535])
		else:
			self.canvas.axes.autoscale(axis='y')

		self.canvas.draw()


	@QtCore.pyqtSlot(int)
	def on_showSpe_stateChanged(self, state):
		self.updateSeriesList()


	@QtCore.pyqtSlot(int)
	def on_showJpg_stateChanged(self, state):
		self.updateSeriesList()


	@QtCore.pyqtSlot(int)
	def on_wlScale_stateChanged(self, state):
		self.canvas.axes.cla()  # clear canvas
		self.plot_spectrum()


	@QtCore.pyqtSlot(int)
	def on_fov2_stateChanged(self, state):
		self.draw_camera_image()


	@QtCore.pyqtSlot(int)
	def on_fov5_stateChanged(self, state):
		self.draw_camera_image()


	@QtCore.pyqtSlot(int)
	def on_graphTitle_stateChanged(self, state):
		if self.graphTitle.isChecked():
			self.canvas.fig.suptitle(datetime.fromtimestamp(self.plotted_spec.header.timestamp / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
			self.canvas.axes.set_title(self.plotted_spec.header.spectrum_type.radiometer.name + " " + self.plotted_spec.header.spectrum_type.optics.name + ", " + str(self.plotted_spec.header.exposure_time) + "ms, {:.2f} °C".format(self.plotted_spec.header.temperature))
		else:
			self.canvas.fig.suptitle('')
			self.canvas.axes.set_title('')

		self.canvas.draw()


	@QtCore.pyqtSlot(bool)
	def on_graphSaveButton_clicked(self, checked):
		name, flt = QtWidgets.QFileDialog.getSaveFileName(self, 'Save File', self.selected_seq_filename + "_" + self.selected_seq_name.split("_")[1] + "_" + str(self.plotted_spectrum_number) + ".png")
		if name != '':
			self.statusBar.showMessage('Saved graph to '+name)
			self.canvas.fig.savefig(name)


	@QtCore.pyqtSlot(bool)
	def on_specSaveButton_clicked(self, checked):
		name, flt = QtWidgets.QFileDialog.getSaveFileName(self, 'Save File', self.selected_seq_filename + "_" + self.selected_seq_name.split("_")[1] + "_" + str(self.plotted_spectrum_number) + ".csv")
		if name != '':
			self.statusBar.showMessage('Saved spectra to '+name)
			rows = []
			for i in self.spectra_list:
				rows.append(i.body)
			with open(name, 'w') as f:
				writer = csv.writer(f, delimiter='\t')
				writer.writerows(zip_longest(*rows))
				f.close()


if __name__ == '__main__':
	app = QtWidgets.QApplication(sys.argv)
	window = MainWindow()
	window.show()
	app.exec_()
